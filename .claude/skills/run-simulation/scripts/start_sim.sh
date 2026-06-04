#!/usr/bin/env bash
# Launch a backtest in the background, redirect output to a log file, and store
# pid/log path in $SIM_STATE/ (.sim_state/ by default, .sim_state_<TUNE_SESSION>/ when set).
#
# By default uses scripts/lite_simulator.py (no prediction-cache build, ~10-30s
# per trial on 1H data). Use --full to fall back to trade_simulator.py with the
# pre-compute pipeline.
#
# Usage:
#   bash start_sim.sh <config.ini>           # default: lite
#   bash start_sim.sh <config.ini> --full    # legacy heavy mode

set -e

mode="lite"
config=""
for arg in "$@"; do
    case "$arg" in
        --full) mode="full";;
        --lite) mode="lite";;
        -*) echo "ERROR: unknown flag $arg" >&2; exit 1;;
        *) [ -z "$config" ] && config="$arg" || { echo "ERROR: extra arg $arg" >&2; exit 1; };;
    esac
done

if [ -z "$config" ]; then
    echo "ERROR: usage: start_sim.sh <config_file.ini> [--lite|--full]" >&2
    exit 1
fi

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
project_root="$(cd "$script_dir/../../../.." && pwd)"
cd "$project_root"

# Honour TUNE_SESSION env var so parallel tuners (one per coin) land in
# distinct .sim_state_<session>/ dirs and don't trample each other. Empty
# TUNE_SESSION -> legacy .sim_state/ path (backward compatible).
if [ -n "${TUNE_SESSION:-}" ]; then
    SIM_STATE=".sim_state_${TUNE_SESSION}"
else
    SIM_STATE=".sim_state"
fi

if [ ! -f "$config" ]; then
    echo "ERROR: config file not found at: $project_root/$config" >&2
    exit 1
fi

if [ -x "$project_root/venv/bin/python" ]; then
    PY="$project_root/venv/bin/python"
elif [ -x "$project_root/.venv/bin/python" ]; then
    PY="$project_root/.venv/bin/python"
else
    PY="$(command -v python || command -v python3)"
    if [ -z "$PY" ]; then
        echo "ERROR: no python interpreter found" >&2
        exit 1
    fi
    echo "WARNING: project venv not found at $project_root/venv — using system $PY"
fi

# Pick simulator based on mode
if [ "$mode" = "lite" ]; then
    SIM_SCRIPT="scripts/lite_simulator.py"
    if [ ! -f "$SIM_SCRIPT" ]; then
        echo "ERROR: $SIM_SCRIPT not found — cannot run lite mode" >&2
        exit 1
    fi
else
    SIM_SCRIPT="trade_simulator.py"
fi

# Refuse to start if a simulation is already running
if [ -f "$SIM_STATE/sim_pid" ]; then
    pid=$(cat "$SIM_STATE/sim_pid" 2>/dev/null || echo "")
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
        echo "ERROR: simulation already running (pid=$pid)"
        echo "Run stop_sim.sh first, or wait for it to finish."
        exit 1
    fi
fi

mkdir -p logs "$SIM_STATE"

ts=$(date +%s)
config_name=$(basename "$config" .ini)
# Prefix the log name with TUNE_SESSION so parallel tuners that launch the same
# iter in the same second land in distinct files. Without it three sessions
# share one log (identical ts+config_name), interleaving output and corrupting
# per-session metric parsing. Empty TUNE_SESSION -> legacy name (unchanged).
sim_log="logs/sim_${TUNE_SESSION:+${TUNE_SESSION}_}${config_name}_${mode}_${ts}.log"

# Launch
nohup "$PY" "$SIM_SCRIPT" "$config" > "$sim_log" 2>&1 &
SIM_PID=$!

# Persist state
echo "$SIM_PID"  > "$SIM_STATE/sim_pid"
echo "$sim_log"  > "$SIM_STATE/log_path"
echo "$config"   > "$SIM_STATE/config"
echo "$ts"       > "$SIM_STATE/start_ts"
echo "$PY"       > "$SIM_STATE/python"
echo "$mode"     > "$SIM_STATE/mode"

echo "Simulation started:"
echo "  pid:    $SIM_PID"
echo "  python: $PY"
echo "  mode:   $mode    (use --full for heavy trade_simulator.py)"
echo "  script: $SIM_SCRIPT"
echo "  config: $config"
echo "  log:    $sim_log"
echo ""
echo "Wait ~5 minutes (full) or ~30 seconds (lite), then run check_sim.sh."
