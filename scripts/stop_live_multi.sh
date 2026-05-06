#!/usr/bin/env bash
# Gracefully terminate all live coin processes started by start_live_multi.sh.
# Sends SIGTERM, waits up to 10s, escalates to SIGKILL.
#
# Usage:
#   bash scripts/stop_live_multi.sh         # stop all
#   bash scripts/stop_live_multi.sh BTC ETH # stop specific coins
set -e

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
project_root="$(cd "$script_dir/.." && pwd)"
cd "$project_root"

if [ ! -d .live_pids ]; then
    echo "No .live_pids/ — nothing running."
    exit 0
fi

# Determine coin list
if [ "$#" -eq 0 ]; then
    shopt -s nullglob
    metas=( .live_pids/*.json )
    shopt -u nullglob
    coins=()
    for m in "${metas[@]}"; do
        coins+=( "$(basename "$m" .json)" )
    done
else
    coins=( "$@" )
fi

if [ ${#coins[@]} -eq 0 ]; then
    echo "No live coins to stop."
    exit 0
fi

VENV_PY="$project_root/venv/bin/python"
[ -x "$VENV_PY" ] || VENV_PY="$(command -v python3 || command -v python)"

for coin in "${coins[@]}"; do
    meta=".live_pids/${coin}.json"
    if [ ! -f "$meta" ]; then
        echo "  $coin: no pid metadata, skipping"
        continue
    fi
    pid=$("$VENV_PY" -c "import json; print(json.load(open('$meta'))['pid'])" 2>/dev/null || echo "")
    if [ -z "$pid" ]; then
        echo "  $coin: meta unreadable"; continue
    fi
    if ! kill -0 "$pid" 2>/dev/null; then
        echo "  $coin: pid=$pid already dead — cleaning meta"
        rm -f "$meta"
        continue
    fi

    echo "  $coin: SIGTERM pid=$pid"
    kill -TERM "$pid" 2>/dev/null || true
    for i in 1 2 3 4 5 6 7 8 9 10; do
        sleep 1
        if ! kill -0 "$pid" 2>/dev/null; then
            echo "    stopped gracefully after ${i}s"
            rm -f "$meta"
            break
        fi
    done
    if kill -0 "$pid" 2>/dev/null; then
        echo "    still alive after 10s — SIGKILL"
        kill -KILL "$pid" 2>/dev/null || true
        rm -f "$meta"
    fi
done

echo ""
echo "Done. Logs preserved in logs/live/."
