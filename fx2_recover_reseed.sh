#!/bin/bash
# Recovery reseed: kill failing trial, reset state to clean coarse search around
# the champion (persistent COMPUTE path), restart with fresh wall-clock.
# Usage: fx2_recover_reseed.sh <track:a|b|c> <wall_clock_hours>
set -u
cd /Users/botnet/Documents/HFTLab/code/mm_position_bot
X="$1"; WCH="$2"
PY=./venv/bin/python
TUNER=.claude/skills/auto-tune-config/scripts/tuner.py
ARCH=champ_archive_c
CCFG=champ_archive_c/champion_config.ini

pkill -f "session fx2_refine_$X run" 2>/dev/null; sleep 2
sp=$(cat .sim_state_fx2_refine_$X/sim_pid 2>/dev/null); [ -n "${sp:-}" ] && kill "$sp" 2>/dev/null; sleep 2
pkill -f "trade_simulator.py tuning_state_fx2_refine_$X/" 2>/dev/null; sleep 1

ts=$(date +%Y%m%d_%H%M%S)
mv tuning_state_fx2_refine_$X tuning_state_fx2_refine_${X}_pre_recover_$ts 2>/dev/null
rm -rf .sim_state_fx2_refine_$X 2>/dev/null

export PREDICTION_CACHE_SUFFIX=_2y_binance
export TUNE_SCHEMA=params_schema_classic_$X.json
$PY $TUNER --session fx2_refine_$X seed-from-archive --from-archive "$ARCH" --config "$CCFG" 2>&1 \
  | grep -E "re-evaluated|checkpoints|OK|WARNING|ERROR|phase=coarse"

# verify template now points at persistent compute path
$PY - "$X" <<'PY'
import json,sys
X=sys.argv[1]
s=json.load(open(f"tuning_state_fx2_refine_{X}/state.json"))
print(f"  [{X}] template COMPUTE_CANDLES =", s["template_dict"]["SETTINGS"].get("COMPUTE_CANDLES"))
PY

tmux kill-session -t tune_fx2_$X 2>/dev/null
tmux new-session -d -s tune_fx2_$X "export TUNE_SCHEMA=params_schema_classic_$X.json && export PREDICTION_CACHE_SUFFIX=_2y_binance && $PY $TUNER --session fx2_refine_$X run --wall-clock-hours $WCH --max-iters 60 > /tmp/tune_fx2_$X.log 2>&1"
sleep 5
echo "  [$X] restarted (wall-clock ${WCH}h); first trial: $(grep -E 'trial #|param=' tuning_state_fx2_refine_$X/logs/tuner.log 2>/dev/null | tail -1)"
echo "  [$X] DISARMED count: $(grep -c DISARMED tuning_state_fx2_refine_$X/logs/tuner.log 2>/dev/null)"
echo "RECOVER_DONE track=$X"
