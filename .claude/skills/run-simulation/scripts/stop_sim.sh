#!/usr/bin/env bash
# Gracefully terminate the running simulation. The .sim_state/log_path file
# is preserved so final_report.py can still parse the log afterwards.

set -e

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
project_root="$(cd "$script_dir/../../../.." && pwd)"
cd "$project_root"

# Honour TUNE_SESSION env var (matches start_sim.sh).
if [ -n "${TUNE_SESSION:-}" ]; then
    SIM_STATE=".sim_state_${TUNE_SESSION}"
else
    SIM_STATE=".sim_state"
fi

if [ ! -d "$SIM_STATE" ]; then
    echo "No active simulation state."
    exit 0
fi

pid=$(cat "$SIM_STATE/sim_pid" 2>/dev/null || echo "")

if [ -z "$pid" ]; then
    echo "No pid recorded; nothing to stop."
    exit 0
fi

if ! kill -0 "$pid" 2>/dev/null; then
    echo "Simulation pid=$pid already finished."
    exit 0
fi

kill -TERM "$pid" 2>/dev/null || true
# Give it 5 seconds to flush
for i in 1 2 3 4 5; do
    if ! kill -0 "$pid" 2>/dev/null; then
        echo "Simulation pid=$pid stopped (SIGTERM)."
        exit 0
    fi
    sleep 1
done

# Still alive — force kill
kill -KILL "$pid" 2>/dev/null || true
echo "Simulation pid=$pid stopped (SIGKILL)."
