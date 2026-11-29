#!/bin/sh
# Collect evidence and refresh proposals. Never approve or execute CRM changes.
set -eu
PROJECT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$PROJECT_DIR"
# Optional private shell file containing BELLHAVEN_API_TOKEN; ignored by Git.
if [ -f .env ]; then
    set -a
    . ./.env
    set +a
fi
: "${BELLHAVEN_API_TOKEN:?Set BELLHAVEN_API_TOKEN in the environment or private .env file}"
PYTHON="$PROJECT_DIR/.venv/bin/python"
"$PYTHON" collector.py
"$PYTHON" app.py --refresh-only
