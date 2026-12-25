#!/usr/bin/env bash
# One-click Wren Assistant launcher for Linux
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo "=== Launching Wren Everyday Assistant ==="

# Token comes from WREN_AUTH_TOKEN or ~/.config/wren/auth-token. There is no built-in password.

# Check virtualenv
if [ -f ".venv/bin/python" ]; then
    PYTHON_EXEC=".venv/bin/python"
else
    PYTHON_EXEC="$(which python3)"
fi

# Detect display
if [ -n "${DISPLAY:-}" ]; then
    echo "Desktop environment detected ($DISPLAY). Launching native floating window..."
    exec "$PYTHON_EXEC" -m wren.cli --native --host "${WREN_HOST:-127.0.0.1}" "$@"
else
    echo "Headless environment detected. Launching web service on port 8765..."
    exec "$PYTHON_EXEC" -m wren.cli --port 8765 --host "${WREN_HOST:-127.0.0.1}" "$@"
fi
