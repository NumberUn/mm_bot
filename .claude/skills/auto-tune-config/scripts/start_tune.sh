#!/usr/bin/env bash
# Convenience wrapper for tuner.py. Picks venv-python automatically.
set -e

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
project_root="$(cd "$script_dir/../../../.." && pwd)"
cd "$project_root"

if [ -x "$project_root/venv/bin/python" ]; then
    PY="$project_root/venv/bin/python"
elif [ -x "$project_root/.venv/bin/python" ]; then
    PY="$project_root/.venv/bin/python"
else
    PY="$(command -v python3 || command -v python)"
fi

exec "$PY" "$script_dir/tuner.py" "$@"
