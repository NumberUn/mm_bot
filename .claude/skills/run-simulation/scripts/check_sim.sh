#!/usr/bin/env bash
# Print a compact status snapshot of the running simulation: process state,
# last 5 log lines, last balance, last simulated candle timestamp, trade
# counters, and any errors. Designed to fit on a single screen — DO NOT cat
# the whole log.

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
    echo "ERROR: no active simulation state at $SIM_STATE. Run start_sim.sh first."
    exit 1
fi

pid=$(cat "$SIM_STATE/sim_pid" 2>/dev/null || echo "")
log_path=$(cat "$SIM_STATE/log_path" 2>/dev/null || echo "")
config=$(cat "$SIM_STATE/config" 2>/dev/null || echo "")

if [ -z "$log_path" ] || [ ! -f "$log_path" ]; then
    echo "ERROR: log path missing or file not found: $log_path"
    exit 1
fi

# Process state
if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
    status="RUNNING"
else
    status="FINISHED"
fi

# Wall-clock elapsed since start
start_ts=$(cat "$SIM_STATE/start_ts" 2>/dev/null || echo "0")
now=$(date +%s)
elapsed_min=$(( (now - start_ts) / 60 ))

echo "=== $status (pid=$pid, config=$config, wall-elapsed=${elapsed_min}m) ==="
echo ""

# Last 5 log lines (raw, useful to see what the simulator is currently doing)
echo "--- Last 5 log lines ---"
tail -5 "$log_path"
echo ""

# Latest progress percentage
progress=$(grep -E "^Progress: [0-9.]+%$" "$log_path" | tail -1 || true)
[ -z "$progress" ] && progress="Progress: (none yet)"
echo "--- Progress ---"
echo "$progress"

# Latest balance snapshot from per-trade lines: "... Bal 99999.99 ..."
last_bal=$(grep -oE "Bal [0-9]+\.[0-9]+" "$log_path" | tail -1 || true)
[ -z "$last_bal" ] && last_bal="(no fills yet)"
echo "Last balance: $last_bal"

# Simulated time range — first and last "Dt YYYY-MM-DD HH:MM" from per-trade log lines
first_dt=$(grep -oE "Dt [0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}" "$log_path" | head -1 || true)
last_dt=$(grep -oE "Dt [0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}" "$log_path" | tail -1 || true)
[ -z "$first_dt" ] && first_dt="(none yet)"
[ -z "$last_dt"  ] && last_dt="(none yet)"
echo "Sim period:   $first_dt  ->  $last_dt"

# Compute simulated days if both are present
if [ "$first_dt" != "(none yet)" ] && [ "$last_dt" != "(none yet)" ]; then
    first_clean="${first_dt#Dt }"
    last_clean="${last_dt#Dt }"
    days=$(python3 -c "
import datetime
a=datetime.datetime.strptime('$first_clean','%Y-%m-%d %H:%M')
b=datetime.datetime.strptime('$last_clean','%Y-%m-%d %H:%M')
print(int((b-a).total_seconds()/86400))
" 2>/dev/null || echo "?")
    echo "Sim days:     $days  (5-month threshold = 150 days)"
fi
echo ""

# Trade counters (last block printed by run_simulation)
echo "--- Trade counters (most recent block) ---"
grep -E "^(Stop Losses|Take Profits|Timeout Closes|Trend Limit|Trend Trigger|Limit Orders|Fees):" "$log_path" | tail -8 || echo "(no counters yet)"
echo ""

# Errors — only flag real Python tracebacks / exception-style lines
echo "--- Errors detected ---"
err=$(grep -nE "(Traceback \(most recent call last\)|^[A-Z][a-zA-Z]*Error:|^ERROR:|FileNotFoundError|KeyError:|ValueError:|RuntimeError:)" "$log_path" | tail -5 || true)
if [ -z "$err" ]; then
    echo "(none)"
else
    echo "$err"
fi
