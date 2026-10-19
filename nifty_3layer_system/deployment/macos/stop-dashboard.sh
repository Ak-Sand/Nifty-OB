#!/usr/bin/env bash
# Stop the NIFTY scalping dashboard on macOS.
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PID_FILE="${PROJECT_ROOT}/data/dashboard.pid"

stopped=0

if [[ -f "${PID_FILE}" ]]; then
  PID="$(cat "${PID_FILE}" 2>/dev/null || true)"
  if [[ -n "${PID}" ]] && kill -0 "${PID}" 2>/dev/null; then
    kill "${PID}" 2>/dev/null || true
    stopped=$((stopped + 1))
  fi
  rm -f "${PID_FILE}"
fi

# Catch any stragglers started outside this script.
while read -r pid; do
  [[ -z "${pid}" ]] && continue
  kill "${pid}" 2>/dev/null || true
  stopped=$((stopped + 1))
done < <(pgrep -f "run_dashboard.py" 2>/dev/null || true)

# Also free the bind port (old processes without matching pidfile / cmdline).
PORT="${SCALPING_PORT:-8000}"
if command -v lsof >/dev/null 2>&1; then
  while read -r pid; do
    [[ -z "${pid}" ]] && continue
    kill "${pid}" 2>/dev/null || true
    sleep 0.2
    kill -9 "${pid}" 2>/dev/null || true
    stopped=$((stopped + 1))
  done < <(lsof -tiTCP:"${PORT}" -sTCP:LISTEN 2>/dev/null || true)
fi

sleep 1
echo "Stopped ${stopped} dashboard process(es)."
