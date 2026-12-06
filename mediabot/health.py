import asyncio
import time
from pathlib import Path

HEARTBEAT = Path("/tmp/mediabot-heartbeat")


async def keep_healthy():
    while True:
        HEARTBEAT.touch()
        await asyncio.sleep(10)


def healthy(path=HEARTBEAT):
    try:
        return time.time() - path.stat().st_mtime < 45
    except OSError:
        return False


if __name__ == "__main__":
    raise SystemExit(0 if healthy() else 1)
