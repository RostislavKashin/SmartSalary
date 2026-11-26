#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
if [ "$(uname -s)" != Darwin ]; then
    echo "Build on macOS with a native Python 3.12 interpreter." >&2
    exit 1
fi
exec .venv/bin/python -m PyInstaller --clean --noconfirm payroll.spec
