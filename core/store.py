"""Crash-safe JSON persistence and SHA-256 deduplication. Standard library only.

atomic_write_json: unique temp file in the same folder -> flush + fsync -> os.replace, and the last
good copy is kept as <name>.bak. load_json: a corrupt file is moved aside to <name>.corrupt-<ns>
(never silently overwritten) and the .bak is used instead.
"""
import hashlib
import json
import os
import glob
import shutil
import tempfile
import time
from pathlib import Path


KEEP_CORRUPT = 5        # quarantined copies kept per file
STALE_TMP_SECONDS = 3600  # a temp file this old belongs to a writer that died


def _read(path):
    """Parsed JSON, or raise ValueError/OSError. An empty file counts as corrupt."""
    return json.loads(Path(path).read_text("utf-8"))


def _backup_path(path):
    return Path(f"{path}.bak")


def _replace(src, dst):
    for attempt in range(5):  # Windows: antivirus/indexers can hold the target for a moment
        try:
            return os.replace(src, dst)
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.05)


def _prune(path):
    """Keep disk use bounded: only the newest quarantined copies, and no leftovers of dead writers."""
    for old in sorted(path.parent.glob(glob.escape(path.name) + ".corrupt-*"))[:-KEEP_CORRUPT]:
        _unlink(old)
    for tmp in path.parent.glob(glob.escape(path.name) + ".*.tmp"):
        try:
            if time.time() - tmp.stat().st_mtime > STALE_TMP_SECONDS:
                _unlink(tmp)
        except OSError:
            pass


def _unlink(path):
    try:
        path.unlink()
    except OSError:
        pass


def atomic_write_json(path, value, indent=2):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _prune(path)
    data = json.dumps(value, indent=indent, ensure_ascii=False)  # fail before touching any file
    try:
        _read(path)
        shutil.copyfile(path, _backup_path(path))  # only a file that parses becomes the backup
    except (OSError, ValueError):
        pass
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        _replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_json(path, default):
    path = Path(path)
    try:
        return _read(path)
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        try:
            path.replace(f"{path}.corrupt-{time.time_ns()}")  # keep the evidence, free the name
        except OSError:
            pass
        _prune(path)
    try:
        return _read(_backup_path(path))
    except (OSError, ValueError):
        return default


def digest(content):
    """SHA-256 hex of text, bytes, or any JSON value (keys sorted, so order does not matter)."""
    if isinstance(content, str):
        content = content.encode("utf-8")
    elif not isinstance(content, (bytes, bytearray)):
        content = json.dumps(content, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(content).hexdigest()


class SeenStore:
    """Persistent set of content hashes: claim() is True only the first time, even across restarts.

    Keeps the newest `limit` hashes. claim() raises if it cannot save, so a caller never sends
    something it could not record.
    """

    def __init__(self, path, limit=20_000):
        self.path, self.limit = Path(path), limit
        data = load_json(self.path, {})
        hashes = data.get("hashes") if isinstance(data, dict) else None
        self._hashes = dict.fromkeys(h for h in hashes or [] if isinstance(h, str))

    def _save(self):
        atomic_write_json(self.path, {"hashes": list(self._hashes)}, indent=None)

    def claim(self, content):
        key = digest(content)
        if key in self._hashes:
            return False
        self._hashes[key] = None
        while len(self._hashes) > self.limit:
            del self._hashes[next(iter(self._hashes))]
        try:
            self._save()
        except BaseException:
            self._hashes.pop(key, None)
            raise
        return True

    def release(self, content):
        if self._hashes.pop(digest(content), 0) != 0:
            self._save()
