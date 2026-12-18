"""Supervise factory + dashboard; restart if either dies. Run under caffeinate."""

from __future__ import annotations

import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOGS = ROOT / "logs"
LOGS.mkdir(exist_ok=True)


def spawn(name: str, args: list[str]) -> subprocess.Popen:
    log = open(LOGS / f"{name}.log", "a", buffering=1)
    p = subprocess.Popen(args, cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT)
    print(f"started {name} pid={p.pid}", flush=True)
    return p


def main() -> None:
    py = str(ROOT / ".venv/bin/python")
    uv = str(ROOT / ".venv/bin/uvicorn")
    procs = {
        "factory": spawn("factory", [py, "main.py"]),
        "dashboard": spawn(
            "dashboard",
            [uv, "dashboard.app:app", "--host", "127.0.0.1", "--port", "8787"],
        ),
    }

    def stop(*_):
        for p in procs.values():
            if p.poll() is None:
                p.terminate()
        sys.exit(0)

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    specs = {
        "factory": [py, "main.py"],
        "dashboard": [uv, "dashboard.app:app", "--host", "127.0.0.1", "--port", "8787"],
    }
    while True:
        for name, args in specs.items():
            p = procs[name]
            if p.poll() is not None:
                print(f"{name} exited code={p.returncode}; restarting", flush=True)
                procs[name] = spawn(name, args)
        time.sleep(3)


if __name__ == "__main__":
    main()
