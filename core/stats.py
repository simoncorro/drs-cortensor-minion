"""Small persistent counters, one file per process (data/stats/<name>.json), summed for reports.

Each file has a single writer (daemons are single-instance), so there are no write races. Counters
accumulate across restarts; `started` and `restarts` describe the current run. Monitoring only: a
lost increment is acceptable, a crash is not.
"""
import threading
import time
from pathlib import Path

from .store import atomic_write_json, load_json


class Stats:
    def __init__(self, path, clock=time.time):
        self.path, self._lock = Path(path), threading.Lock()
        data = load_json(self.path, {})
        data = data if isinstance(data, dict) else {}
        counters = data.get("counters")
        self.counters = {k: v for k, v in (counters if isinstance(counters, dict) else {}).items()
                         if isinstance(v, int) and not isinstance(v, bool)}
        previous = data.get("restarts")
        self.restarts = (previous if isinstance(previous, int) else 0) + 1
        self.started = clock()
        self.flush()

    def flush(self):
        atomic_write_json(self.path, {"counters": self.counters, "restarts": self.restarts,
                                      "started": self.started}, indent=None)

    def inc(self, key, n=1):
        with self._lock:
            self.counters[key] = self.counters.get(key, 0) + n
            self.flush()


def read_all(folder):
    """{process name: stats dict} for every readable file."""
    found = {}
    for path in sorted(Path(folder).glob("*.json")):
        data = load_json(path, None)
        if isinstance(data, dict):
            found[path.stem] = data
    return found


def totals(folder):
    """Counters summed over every process."""
    total = {}
    for data in read_all(folder).values():
        counters = data.get("counters")
        for key, value in (counters.items() if isinstance(counters, dict) else ()):
            if isinstance(value, int) and not isinstance(value, bool):
                total[key] = total.get(key, 0) + value
    return total
