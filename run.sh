#!/usr/bin/env bash
# run.sh — sets up (or reuses) a local .venv and starts meshchat.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

VENV_DIR="$SCRIPT_DIR/.venv"

if [ ! -d "$VENV_DIR" ]; then
    echo "[run.sh] No .venv found, creating one …"
    python3 -m venv "$VENV_DIR"
fi

VENV_PYTHON="$VENV_DIR/bin/python3"

if [ ! -x "$VENV_PYTHON" ]; then
    echo "[run.sh] .venv looks broken (no python3 inside). Recreating it …"
    rm -rf "$VENV_DIR"
    python3 -m venv "$VENV_DIR"
fi

# shellcheck disable=SC1091
source "$VENV_DIR/bin/activate"

# Only install when requirements.txt changed since the last successful
# install: starts faster and works without internet access.
STAMP="$VENV_DIR/.installed-requirements"
if [ ! -f "$STAMP" ] || [ "$(cat requirements.txt)" != "$(cat "$STAMP")" ]; then
    echo "[run.sh] Installing dependencies …"
    # The venv's own "python -m pip" (not a bare "pip"), so we never
    # accidentally fall back to the system pip.
    "$VENV_PYTHON" -m pip install --quiet --disable-pip-version-check -r requirements.txt
    cp requirements.txt "$STAMP"
fi

if [ ! -f "$SCRIPT_DIR/.env" ]; then
    if [ -f "$SCRIPT_DIR/.env.example" ]; then
        echo "[run.sh] No .env found — copying .env.example to .env."
        echo "[run.sh] Edit .env (MESHCORE_TCP_HOST for WiFi or MESHCORE_SERIAL_PORT for USB) before your next run."
        cp "$SCRIPT_DIR/.env.example" "$SCRIPT_DIR/.env"
    else
        echo "[run.sh] Warning: no .env and no .env.example found — using built-in defaults."
    fi
fi

if [ "${1:-}" = "--setup-only" ]; then
    echo "[run.sh] Setup done (venv + dependencies ready). Not starting meshchat."
    exit 0
fi

echo "[run.sh] Starting meshchat …"
exec "$VENV_PYTHON" meshchat.py "$@"
