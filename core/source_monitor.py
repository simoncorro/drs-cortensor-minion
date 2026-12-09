"""Watch source pages for changes by SHA-256. No AI calls.

Usage: python -m core.source_monitor [--once]
Also provides the shared pieces of every daemon: PidLock, fetch and run_loop.
"""
import argparse
import hashlib
import http.client
import json
import collections
import logging
import logging.handlers
import os
import re
import signal
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from config.settings import load_settings

from . import store
from .notify import alert, send_telegram
from .stats import Stats
from .watchdog import CycleTimeout, ShutdownRequested, Watchdog

if os.name == "nt":
    import msvcrt
else:
    import fcntl

TIMEOUT = 8
BACKOFF = (1, 2, 4, 8)
MAX_BYTES = 5 * 1024 * 1024
LOG_MAX_BYTES = 5 * 1024 * 1024  # per file; with 2 backups a daemon never uses more than ~15 MB of log
LOG_BACKUPS = 2
SHUTDOWN_GRACE = 5      # seconds a running cycle may take to finish once a stop was requested
ALERT_COOLDOWN = 900    # seconds between watchdog alerts, so a storm of timeouts sends one message
LOCK_BYTE = 1 << 30  # lock far past the content so the PID stays readable


class AlreadyRunning(RuntimeError):
    pass


class PidLock:
    """<name>.pid holding an OS lock: the system frees it if the process dies, so it never goes stale."""

    def __init__(self, path):
        self.path, self._handle = Path(path), None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+", encoding="ascii")
        try:
            handle.seek(LOCK_BYTE)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as err:
            handle.close()
            raise AlreadyRunning(f"{self.path.name} is held by another process") from err
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        self._handle = handle
        return self

    def __exit__(self, *exc):
        self._handle.close()


def is_running(path):
    if not Path(path).exists():
        return False
    try:
        with PidLock(path):
            return False
    except AlreadyRunning:
        return True


def _transient(err):
    if isinstance(err, urllib.error.HTTPError):
        return err.code >= 500  # a 4xx is an answer
    return isinstance(err, (OSError, http.client.HTTPException))  # DNS, timeouts, resets


def fetch(url, opener=urllib.request.urlopen, sleep=time.sleep):
    """GET with an 8 s limit per attempt and exponential backoff. Safe to repeat; never use for sends."""
    request = urllib.request.Request(url, headers={"User-Agent": "drs-agent/1.0"})
    for delay in (*BACKOFF, None):
        try:
            deadline = time.monotonic() + TIMEOUT
            with opener(request, timeout=TIMEOUT) as response:
                body = bytearray()
                while chunk := response.read1(65536):
                    body += chunk
                    if len(body) > MAX_BYTES:
                        raise ValueError("response larger than 5 MB")
                    if time.monotonic() > deadline:
                        raise TimeoutError("response too slow")
                return bytes(body)
        except Exception as err:
            if delay is None or not _transient(err):
                raise
            sleep(delay)


def log_handler(path, max_bytes=LOG_MAX_BYTES, backups=LOG_BACKUPS):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(path, maxBytes=max_bytes, backupCount=backups,
                                                   encoding="utf-8")  # pythonw has no console
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    return handler


def _install_signals(stop, received):
    """SIGINT/SIGTERM (and Ctrl+Break on Windows) request a clean stop. Returns a function that undoes it."""
    def handler(signum, frame):
        received.append(signal.Signals(signum).name)
        stop.set()

    previous = {}
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        if (signum := getattr(signal, name, None)) is None:
            continue
        try:
            previous[signum] = signal.signal(signum, handler)
        except ValueError:  # not the main thread: the caller must stop us with the event instead
            pass

    def restore():
        for signum, old in previous.items():
            if old is not None:
                signal.signal(signum, old)
    return restore


def run_loop(name, cycle, settings, once=False, *, stop=None, install_signals=True,
             notify=send_telegram, clock=time.monotonic):
    """Single instance, survives anything a cycle does.

    - Every cycle runs under a watchdog (settings.cycle_timeout_seconds): a hung one is abandoned,
      logged, alerted by Telegram (at most once per ALERT_COOLDOWN) and the next cycle starts.
    - A failed cycle is logged and the loop goes on. A heartbeat file is written after each cycle.
    - SIGINT/SIGTERM finish the loop cleanly: lock released, log closed, data/<name>.last_exit.json saved.
    """
    data, logs = settings.root / "data", settings.root / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger(name)
    handler = log_handler(logs / f"{name}.log")
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    stop, received = stop or threading.Event(), collections.deque(maxlen=4)
    restore = _install_signals(stop, received) if install_signals else (lambda: None)
    watchdog, timeout, last_alert = Watchdog(), settings.cycle_timeout_seconds, None
    try:
        with PidLock(data / f"{name}.pid"):
            stats = Stats(data / "stats" / f"{name}.json")
            while not stop.is_set():
                error, alerted = None, False
                try:
                    for message in watchdog.run(lambda: list(cycle()), timeout, stop, SHUTDOWN_GRACE):
                        log.warning(message)
                    stats.inc("cycles_ok")
                except ShutdownRequested:
                    break
                except CycleTimeout as err:
                    error = f"CycleTimeout: {name}: {err}"
                    log.error(error)
                    stats.inc("cycles_timeout")
                    if last_alert is None or clock() - last_alert >= ALERT_COOLDOWN:
                        last_alert = clock()
                        alerted = alert(settings, f"[{settings.root.name}] {name}: cycle hung "
                                                  f"(>{timeout:g}s), aborted, continuing", notify, log)
                except Exception as err:
                    error = f"{type(err).__name__}: {err}"
                    log.error(error)
                    stats.inc("cycles_failed")
                save_json(data / f"{name}.heartbeat.json", {"ts": time.time(), "error": error, "alerted": alerted})
                if once:
                    return 1 if error else 0
                stop.wait(settings.poll_seconds)
            reason = received[-1] if received else "stop requested"
            log.info("shutting down: %s", reason)
            save_json(data / f"{name}.last_exit.json", {"ts": time.time(), "reason": reason})
            return 0
    except AlreadyRunning as err:
        log.warning(str(err))
        return 2
    finally:
        restore()
        log.removeHandler(handler)
        handler.close()


def load_json(path, default):
    return store.load_json(path, default)


def save_json(path, value):
    store.atomic_write_json(path, value)  # fsync + os.replace + .bak; see core.store


def digest(body):
    """Ignore script, style, comments and spacing, which change on every page load."""
    body = re.sub(rb"(?is)<(script|style)\b.*?</\1\s*>|<!--.*?-->", b" ", body)
    return hashlib.sha256(b" ".join(body.split())).hexdigest()


def cycle(settings, fetch=fetch):
    path = settings.root / "data" / "sources.json"
    state, messages, errors = load_json(path, {}), [], []
    for url in settings.source_urls:
        try:
            new = digest(fetch(url))
        except Exception as err:  # one broken source must not hide the others
            errors.append(f"{url}: {type(err).__name__}: {err}")
            continue
        if url in state and state[url] != new:
            messages.append(f"CHANGED {url}")
        state[url] = new
    save_json(path, state)
    yield from messages
    if errors:
        raise RuntimeError("; ".join(errors))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="core.source_monitor")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    settings = load_settings()
    return run_loop("source_monitor", lambda: cycle(settings), settings, args.once)


if __name__ == "__main__":
    raise SystemExit(main())
