"""State on disk: atomic JSON, the task ledger and a single-instance lock."""
import contextlib
import json
import os
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl


def read_json(path, default):
    """A corrupt file raises: silently starting over would allow resends."""
    path = Path(path)
    return json.loads(path.read_text("utf-8")) if path.exists() else default


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())  # the idempotency key must survive a power cut
    tmp.replace(path)


class Ledger:
    """One row per task that was sent, or may have been sent."""

    def __init__(self, path):
        self.path = Path(path)
        self.reload()

    def reload(self):
        entries = read_json(self.path, [])
        if not isinstance(entries, list):
            raise ValueError(f"{self.path} is not a list of rows")
        self.entries = entries

    def find(self, task_id):
        return next((row for row in self.entries if row["task"] == task_id), None)

    def save(self):
        write_json(self.path, self.entries)

    def resolve(self, task_id, outcome):
        """Settle an unconfirmed row after checking the remote side by hand."""
        if outcome not in ("done", "forget"):
            raise ValueError("outcome must be 'done' or 'forget'")
        row = self.find(task_id)
        if not row:
            raise KeyError(task_id)
        if outcome == "done":
            row["state"] = "done"
        else:
            self.entries.remove(row)
        self.save()


class AlreadyRunning(RuntimeError):
    pass


@contextlib.contextmanager
def single_instance(directory, name):
    """Hold <directory>/<name>.lock. The OS drops it if the process dies, so nothing needs cleaning up."""
    path = Path(directory) / f"{name}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = os.open(path, os.O_RDWR | os.O_CREAT)
    try:
        try:
            if os.name == "nt":
                msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as err:
            raise AlreadyRunning(f"{name} is already running ({path} is locked)") from err
        yield path
    finally:
        os.close(handle)
