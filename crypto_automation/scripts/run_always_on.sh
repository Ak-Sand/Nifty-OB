#!/usr/bin/env bash
# Keeps ATM running on this Mac and fights idle sleep.
# Closing the lid can still sleep a MacBook — for true 24/7 use a VPS.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
mkdir -p logs data
chmod +x "$ROOT/scripts/run_always_on.sh"
echo "ATM always-on starting. Dashboard: http://127.0.0.1:8787"
echo "Leave the Mac plugged in. Lid close may still stop trading."
exec /usr/bin/caffeinate -dims "$ROOT/.venv/bin/python" "$ROOT/scripts/supervise.py"
