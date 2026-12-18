# macOS deployment

## One-time setup

```bash
cd nifty_3layer_system
bash deployment/macos/setup-macos.sh
```

Installs Homebrew `libomp` (xgboost) and `ta-lib`, creates `.venv`, installs `requirements.txt`.

You also need a local `.env` (copy `.env.example` and fill in your Dhan credentials). `.env` is never committed.

## Start / stop

```bash
bash deployment/macos/start-dashboard.sh    # detached background server
bash deployment/macos/stop-dashboard.sh     # stop it
```

Dashboard: http://127.0.0.1:8000

Logs: `data/dashboard.log` — PID: `data/dashboard.pid`

## Options

| Variable | Default | Meaning |
|----------|---------|---------|
| `SCALPING_HOST` | `127.0.0.1` | Bind address (keep loopback; the API can place real orders) |
| `SCALPING_PORT` | `8000` | Port |
| `SCALPING_LOG_LEVEL` | `info` | uvicorn log level |

Run a second experimental copy on another port:

```bash
SCALPING_PORT=8001 bash deployment/macos/start-dashboard.sh
```

## Notes

- The server is launched with `start_new_session=True` so it survives closing the terminal.
- Startup fails loudly with the last log lines if the app crashes during boot.
- Stop-loss and trailing SL remain app-managed; the dashboard must be running for them to fire.
