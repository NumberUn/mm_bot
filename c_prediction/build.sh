#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

OS=$(uname -s)
case "$OS" in
    Darwin) EXT="dylib"; EXTRA="-dynamiclib" ;;
    *)      EXT="so";    EXTRA="-shared" ;;
esac

# On macOS, explicitly set -arch to match the Python interpreter.
# On Linux, cc targets the native arch by default — no flag needed.
ARCH=""
if [ "$OS" = "Darwin" ] && command -v python3 &>/dev/null; then
    PY_ARCH=$(python3 -c "import platform; print(platform.machine())" 2>/dev/null || true)
    if [ -n "$PY_ARCH" ]; then
        ARCH="-arch ${PY_ARCH}"
    fi
fi

OUT="libprediction.${EXT}"
echo "Building ${OUT} (${ARCH:-native}) ..."
cc -O2 -fPIC ${EXTRA} ${ARCH} \
   -o "${OUT}" prediction_engine.c -lm

echo "Done: $(pwd)/${OUT}"
