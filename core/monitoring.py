"""Periodic Telegram heartbeat: uptime, cycles, errors absorbed by the circuit breaker, sends."""
import contextlib
import sqlite3
import time

from . import stats
from .source_monitor import is_running
from .store import atomic_write_json, load_json

DAEMONS = ("watcher", "source_monitor")
STATE = "telegram_heartbeat.json"


def format_uptime(seconds):
    minutes = max(0, int(seconds)) // 60
    days, rest = divmod(minutes, 1440)
    hours, minutes = divmod(rest, 60)
    return f"{days}d {hours}h" if days else f"{hours}h {minutes}m"


def sent_total(settings):
    """Completed sends in the history. Read-only: it never creates or changes the database."""
    path = settings.root / "data" / "history.db"
    if not path.is_file():
        return 0
    try:
        with contextlib.closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=5)) as db:
            return db.execute("SELECT COUNT(*) FROM attempts WHERE state = 'sent'").fetchone()[0]
    except sqlite3.Error:
        return 0


def uptime(settings, now):
    """Since the oldest daemon that is running now; None if none is."""
    folder, data = settings.root / "data" / "stats", settings.root / "data"
    starts = [info.get("started") for name, info in stats.read_all(folder).items()
              if name in DAEMONS and is_running(data / f"{name}.pid") and isinstance(info.get("started"), (int, float))]
    return now - min(starts) if starts else None


def summary(settings, now):
    total = stats.totals(settings.root / "data" / "stats")
    up = uptime(settings, now)
    return (f"[{settings.root.name}] HEARTBEAT activo {'n/d' if up is None else format_uptime(up)} | "
            f"ciclos ok {total.get('cycles_ok', 0)}, fallidos {total.get('cycles_failed', 0)}, "
            f"timeouts {total.get('cycles_timeout', 0)} | "
            f"breaker: {total.get('breaker_recovered', 0)} recuperados | envíos {sent_total(settings)}")


def maybe_heartbeat(settings, notify, now=None):
    """Send the summary when `telegram_heartbeat_minutes` have passed. The first call only sets the baseline.

    Returns log messages. A failed send is not recorded, so the next cycle retries it.
    """
    minutes = getattr(settings, "telegram_heartbeat_minutes", 0)
    if not (settings.telegram_bot_token and settings.telegram_chat_id) or minutes <= 0:
        return []
    now = time.time() if now is None else now
    path = settings.root / "data" / STATE
    state = load_json(path, None)
    last = state.get("last") if isinstance(state, dict) else None
    if not isinstance(last, (int, float)):
        atomic_write_json(path, {"last": now})
        return []
    if now - last < minutes * 60:
        return []
    try:
        notify(settings, summary(settings, now))
    except Exception as err:  # type only: the text can contain the URL with the token
        return [f"Telegram heartbeat failed: {type(err).__name__}"]
    atomic_write_json(path, {"last": now})
    return []
