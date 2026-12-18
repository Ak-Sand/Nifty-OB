# Secrets hygiene and history purge

## Immediate (done in repo)

- `.env`, runtime DB, PIDs, and live state JSON are gitignored.
- Those paths are removed from the git index (`git rm --cached`) so local files stay on disk.
- `.env.example` remains the only committed credential template.

## You must rotate (treat as compromised)

These were historically tracked on `origin/master`. Rotate **now** in Dhan / Telegram, then update your local `.env` only:

1. Dhan access token (`DHAN_ACCESS_TOKEN`)
2. Dhan API key / secret (`DHAN_API_KEY`, `DHAN_API_SECRET`) if still valid
3. Telegram bot token (`TELEGRAM_BOT_TOKEN`) if present

Never commit `.env` again.

## History purge (requires your explicit force-push approval)

Stopping tracking does **not** remove secrets from old commits. To purge history:

```bash
# Install once: brew install git-filter-repo
cd /Users/akash/Documents/Nifty-OB

git filter-repo --invert-paths \
  --path nifty_3layer_system/.env \
  --path nifty_3layer_system/data/trading_metrics.db \
  --path nifty_3layer_system/data/position_risk.json \
  --path nifty_3layer_system/data/trading_mode.json \
  --force

# Re-add origin if filter-repo removed it:
git remote add origin https://github.com/Ak-Sand/Nifty-OB.git

# ONLY after you explicitly approve a force-push:
git push --force --all origin
git push --force --tags origin
```

Until that force-push, old blobs remain on GitHub. Rotate credentials regardless.
