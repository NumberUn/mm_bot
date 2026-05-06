#!/usr/bin/env bash
# Launch live main.py for every per-coin INI in live_configs/ (excluding _template).
# Each coin runs as its own background process via start_live_coin.py.
#
# Pre-requisites:
#   1. live_configs/secrets.ini with real values (not placeholder).
#   2. Per-coin INIs generated via generate_live_configs.py.
#
# Usage:
#   bash scripts/start_live_multi.sh           # launch all
#   bash scripts/start_live_multi.sh --dry-run # show plan only
set -e

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
project_root="$(cd "$script_dir/.." && pwd)"
cd "$project_root"

DRY_RUN=""
if [ "$1" = "--dry-run" ]; then DRY_RUN="--dry-run"; fi

if [ ! -f live_configs/secrets.ini ]; then
    echo "ERROR: live_configs/secrets.ini missing. Copy from secrets.ini.example and fill in." >&2
    exit 1
fi

shopt -s nullglob
configs=( live_configs/*.ini )
shopt -u nullglob

# Filter: exclude _template.ini and secrets.ini
to_launch=()
for f in "${configs[@]}"; do
    name="$(basename "$f")"
    case "$name" in
        _template.ini|secrets.ini|secrets.ini.example) continue;;
    esac
    coin="${name%.ini}"
    to_launch+=("$coin")
done

if [ ${#to_launch[@]} -eq 0 ]; then
    echo "ERROR: no per-coin configs found in live_configs/. Run scripts/generate_live_configs.py first." >&2
    exit 1
fi

echo "About to launch ${#to_launch[@]} coins:"
echo "  ${to_launch[@]}"
if [ -n "$DRY_RUN" ]; then
    echo "(dry-run mode — no actual launches)"
fi

# Sanity check: confirm secrets are filled
if grep -q "CHANGE_ME" live_configs/secrets.ini; then
    echo "ERROR: live_configs/secrets.ini still has CHANGE_ME placeholders. Fill in real values." >&2
    exit 1
fi

VENV_PY="$project_root/venv/bin/python"
[ -x "$VENV_PY" ] || VENV_PY="$(command -v python3 || command -v python)"

mkdir -p .live_pids logs/live

ok=0; fail=0
for coin in "${to_launch[@]}"; do
    if [ -n "$DRY_RUN" ]; then
        "$VENV_PY" scripts/start_live_coin.py "$coin" --dry-run
        echo ""
        continue
    fi

    # Skip if already running
    pid_meta=".live_pids/${coin}.json"
    if [ -f "$pid_meta" ]; then
        existing_pid=$("$VENV_PY" -c "import json; print(json.load(open('$pid_meta'))['pid'])" 2>/dev/null || echo "")
        if [ -n "$existing_pid" ] && kill -0 "$existing_pid" 2>/dev/null; then
            echo "  $coin: already running (pid=$existing_pid), skipping"
            continue
        fi
    fi

    if "$VENV_PY" scripts/start_live_coin.py "$coin"; then
        ok=$((ok+1))
        # Stagger launches by 1s — avoids rate-limit storms on OKX REST init
        sleep 1
    else
        fail=$((fail+1))
        echo "  $coin: launch FAILED"
    fi
done

echo ""
echo "Done. launched=$ok  failed=$fail"
echo "Monitor: tail -f logs/live/<COIN>_*.log"
echo "Stop all: bash scripts/stop_live_multi.sh"
