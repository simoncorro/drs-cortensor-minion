"""Continuous loop with exponential backoff, a STOP file and a single-instance lock."""
import asyncio
import logging
import random
from pathlib import Path

from .state import AlreadyRunning, single_instance

log = logging.getLogger("agent")


def backoff_delay(failures, base=2.0, cap=300.0, jitter=random.random):
    """base, 2*base, 4*base... up to cap; the actual wait falls in the upper half of that."""
    delay = min(cap, base * 2 ** min(failures - 1, 30))
    return delay / 2 + delay / 2 * jitter()


async def watch(cycle, root, interval, once=False, sleep=asyncio.sleep, base=2.0, cap=300.0,
                jitter=random.random):
    """Await cycle() until <root>/STOP appears. Returns 0, 1 (failed --once) or 2 (already running)."""
    stop = Path(root) / "STOP"
    failures = 0
    try:
        with single_instance(Path(root) / "data", "watcher"):
            log.info("watcher_started", extra={"data": {"interval": interval, "once": once}})
            while not stop.exists():
                try:
                    await cycle()
                    failures, wait = 0, interval
                except Exception:  # one bad cycle must not stop the watch
                    failures += 1
                    wait = backoff_delay(failures, base, cap, jitter)
                    log.exception("cycle_failed", extra={"data": {"failures": failures,
                                                                  "retry_in": None if once else round(wait, 1)}})
                    if once:
                        return 1
                if once:
                    return 0
                while wait > 0 and not stop.exists():  # sliced so STOP is noticed quickly
                    await sleep(min(wait, 1))
                    wait -= 1
            log.info("watcher_stopped", extra={"data": {"reason": "STOP file"}})
            return 0
    except AlreadyRunning as err:
        log.warning("already_running", extra={"data": {"detail": str(err)}})
        return 2
