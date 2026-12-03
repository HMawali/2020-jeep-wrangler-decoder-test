#!/bin/bash
# macOS double-click launcher for the Tazer JL Cockpit UI (same UI as run_ui.bat on Windows).
cd "$(dirname "$0")"
echo "Starting Tazer JL Cockpit…  (close this window to stop)"
exec python3 run_ui.py "$@"
