#!/usr/bin/env bash
# Start the NIFTY scalping dashboard on macOS (detached background process).
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PYTHON_EXE="${PROJECT_ROOT}/.venv/bin/python"
RUNNER_SCRIPT="${PROJECT_ROOT}/deployment/common/run_dashboard.py"
LOG_FILE="${PROJECT_ROOT}/data/dashboard.log"
PID_FILE="${PROJECT_ROOT}/data/dashboard.pid"
BIND_HOST="${SCALPING_HOST:-127.0.0.1}"
PORT="${SCALPING_PORT:-8000}"

if [[ ! -x "${PYTHON_EXE}" ]]; then
  echo "Virtualenv missing at ${PYTHON_EXE}" >&2
  echo "Run: bash deployment/macos/setup-macos.sh" >&2
  exit 1
fi

mkdir -p "${PROJECT_ROOT}/data"

if curl -fsS -m 3 "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
  echo "Dashboard already running at http://127.0.0.1:${PORT}"
  exit 0
fi

# Detach into its own session so the server survives the launching terminal
# (plain nohup still dies when the parent's process group is killed).
PID="$("${PYTHON_EXE}" - "${LOG_FILE}" "${PYTHON_EXE}" "${RUNNER_SCRIPT}" \
  --host "${BIND_HOST}" --port "${PORT}" <<'PY'
import subprocess
import sys

log_path, *command = sys.argv[1:]
with open(log_path, "a") as log:
    proc = subprocess.Popen(
        command,
        stdout=log,
        stderr=log,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
print(proc.pid)
PY
)"

if [[ -z "${PID}" ]]; then
  echo "Failed to launch dashboard process." >&2
  exit 1
fi

echo "${PID}" >"${PID_FILE}"

for _ in $(seq 1 40); do
  if curl -fsS -m 2 "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
    echo "Dashboard running at http://127.0.0.1:${PORT} (PID: ${PID})"
    exit 0
  fi
  if ! kill -0 "${PID}" 2>/dev/null; then
    echo "Dashboard process died during startup. Last log lines:" >&2
    tail -n 25 "${LOG_FILE}" >&2 || true
    exit 1
  fi
  sleep 1
done

echo "Dashboard did not become healthy in time. Last log lines:" >&2
tail -n 25 "${LOG_FILE}" >&2 || true
exit 1
