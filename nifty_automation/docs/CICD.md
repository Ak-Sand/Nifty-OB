# CI / CD for Nifty-OB

## Branches

| Branch | Role |
|--------|------|
| `dev` | Integration — day-to-day PRs land here |
| `master` | Production baseline for the trading machine |

## Environments

| Environment | Used by | Secrets |
|-------------|---------|---------|
| `dev` | Optional future paper checks | None for CI |
| `prod` | `release.yml` GitHub Releases | **No** live Dhan tokens |

Create them (after `gh auth login`):

```bash
bash scripts/setup_github_envs.sh Ak-Sand/Nifty-OB
```

Then in GitHub → Settings → Environments → **prod** → add yourself as a required reviewer.

Branch protection on private repos requires GitHub Pro. Until then, use PR discipline (`dev` → `master`) and rely on CI status.

## Workflows

- `.github/workflows/ci.yml` — lint + mocked pytest on PRs/pushes to `dev`/`master`
- `.github/workflows/release.yml` — on `v*` tags (or manual), builds a zip **without** `.env`/DB and publishes a Release

## Operator flow

1. Develop on a feature branch → PR into `dev` → CI green → merge.
2. PR `dev` → `master` → CI green → merge.
3. Tag `vX.Y.Z` on `master` → approve `prod` environment → download Release zip → deploy manually on the Mac.

Never auto-deploy to the live dashboard. Keep app-managed SL/trailing unchanged.
