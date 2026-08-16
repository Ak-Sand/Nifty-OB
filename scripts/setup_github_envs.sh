#!/usr/bin/env bash
# Create GitHub Environments (dev / prod) and optional branch protection.
# Requires: gh auth login
set -euo pipefail

REPO="${1:-Ak-Sand/Nifty-OB}"

echo "Creating environments on ${REPO}..."
gh api --method PUT "repos/${REPO}/environments/dev" --input - <<'EOF'
{
  "wait_timer": 0,
  "prevent_self_review": false,
  "reviewers": [],
  "deployment_branch_policy": {
    "protected_branches": false,
    "custom_branch_policies": true
  }
}
EOF

gh api --method PUT "repos/${REPO}/environments/prod" --input - <<'EOF'
{
  "wait_timer": 0,
  "prevent_self_review": false,
  "reviewers": [],
  "deployment_branch_policy": {
    "protected_branches": true,
    "custom_branch_policies": false
  }
}
EOF

echo "Ensuring remote branches exist..."
git fetch origin 2>/dev/null || true
if ! git show-ref --verify --quiet refs/remotes/origin/dev; then
  echo "Push current HEAD to origin/dev if missing (run from a commit you trust)."
fi

echo "Done. In GitHub UI: Settings → Environments → prod → add required reviewers."
echo "Optional: Settings → Branches → protect master and dev (require CI status checks)."
