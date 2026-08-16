#!/usr/bin/env bash
# Create GitHub Environments (dev / prod).
# Requires network auth to GitHub (gh auth login, or git HTTPS credentials).
set -euo pipefail

REPO="${1:-Ak-Sand/Nifty-OB}"

if command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
  echo "Creating environments on ${REPO} via gh..."
  gh api --method PUT "repos/${REPO}/environments/dev" --input - <<<'{}'
  gh api --method PUT "repos/${REPO}/environments/prod" --input - <<<'{}'
else
  echo "gh not authenticated. Create environments in the UI:"
  echo "  https://github.com/${REPO}/settings/environments"
  exit 1
fi

echo "Created: dev, prod"
echo "Next: GitHub → Settings → Environments → prod → Required reviewers (add yourself)."
echo "Note: branch protection on private repos needs GitHub Pro; use PR discipline instead."
