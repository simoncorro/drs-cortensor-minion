"""Watch source pages for changes by SHA-256. No AI calls.

Usage: python -m core.source_monitor [--once]
Also provides the shared pieces of every daemon: PidLock, fetch and run_loop.
"""
import argparse
import hashlib
import http.client
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from config.settings import load_settings

if os.name == "nt":
    import msvcrt
else:
    import fcntl

TIMEOUT = 8
BACKOFF = (1, 2, 4, 8)
MAX_BYTES = 5 * 1024 * 1024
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


def run_loop(name, cycle, settings, once=False):
    """Single instance; a failed cycle is logged and the loop goes on. Writes a heartbeat after each cycle."""
    data, logs = settings.root / "data", settings.root / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger(name)
    handler = logging.FileHandler(logs / f"{name}.log", encoding="utf-8")  # pythonw has no console
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        with PidLock(data / f"{name}.pid"):
            while True:
                error = None
                try:
                    for message in cycle():
                        log.warning(message)
                except Exception as err:
                    error = f"{type(err).__name__}: {err}"
                    log.error(error)
                save_json(data / f"{name}.heartbeat.json", {"ts": time.time(), "error": error})
                if once:
                    return 1 if error else 0
                time.sleep(settings.poll_seconds)
    except AlreadyRunning as err:
        log.warning(str(err))
        return 2
    finally:
        log.removeHandler(handler)
        handler.close()


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text("utf-8"))
    except (OSError, ValueError):
        return default


def save_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, indent=2), "utf-8")
    os.replace(tmp, path)  # a killed process never leaves half a file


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
