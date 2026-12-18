"""Shared uvicorn runner for the scalping dashboard (macOS, Linux, Windows)."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
import uvicorn


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the NIFTY scalping dashboard server.")
    parser.add_argument("--host", default=os.getenv("SCALPING_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("SCALPING_PORT", "8000")))
    parser.add_argument("--log-level", default=os.getenv("SCALPING_LOG_LEVEL", "info"))
    return parser.parse_args()


def main() -> None:
    os.chdir(PROJECT_ROOT)
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))

    load_dotenv(PROJECT_ROOT / ".env", override=True)
    args = parse_args()
    uvicorn.run(
        "webapp.app:app",
        host=args.host,
        port=args.port,
        log_level=args.log_level,
        reload=False,
    )


if __name__ == "__main__":
    main()
