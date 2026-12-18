#!/usr/bin/env bash
# One-time macOS setup: system libs + .venv + Python dependencies.
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "${PROJECT_ROOT}"

if ! command -v brew >/dev/null 2>&1; then
  echo "Homebrew required: https://brew.sh" >&2
  exit 1
fi

# libomp for xgboost, ta-lib for the pattern analyzer
brew list libomp >/dev/null 2>&1 || brew install libomp
brew list ta-lib >/dev/null 2>&1 || brew install ta-lib

if [[ ! -x "${PROJECT_ROOT}/.venv/bin/python" ]]; then
  python3 -m venv .venv
fi

./.venv/bin/python -m pip install --upgrade pip
./.venv/bin/pip install -r requirements.txt

echo
echo "Setup complete."
echo "Start with: bash deployment/macos/start-dashboard.sh"
