"""Container health probe: heartbeat file freshness, or /health endpoint fallback."""

from __future__ import annotations

import os
import sys
import time
import urllib.request
from pathlib import Path

HEARTBEAT_MAX_AGE_SEC = 120


def main() -> int:
    heartbeat = os.environ.get("HEARTBEAT_FILE", "./data/heartbeat").strip()
    if heartbeat:
        try:
            if time.time() - Path(heartbeat).stat().st_mtime < HEARTBEAT_MAX_AGE_SEC:
                return 0
        except OSError:
            pass
    port = os.environ.get("WEB_PANEL_PORT", "8080")
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as response:
            return 0 if response.status == 200 else 1
    except Exception:  # noqa: BLE001
        return 1


if __name__ == "__main__":
    sys.exit(main())
