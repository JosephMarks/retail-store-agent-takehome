#!/usr/bin/env bash
# One-command launcher: creates a virtualenv on first run, installs the single
# dependency, and starts the interactive agent. Requires python3 (3.9+) and
# ANTHROPIC_API_KEY in the environment.
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -x .venv/bin/python ]; then
    echo "[setup] creating virtualenv and installing dependencies (first run only)..."
    python3 -m venv .venv
    .venv/bin/pip install --quiet --disable-pip-version-check -r requirements.txt
fi

exec .venv/bin/python -m store_agent "$@"
