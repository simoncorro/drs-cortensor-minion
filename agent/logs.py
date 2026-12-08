"""Structured logging: one JSON object per line. Use `log.info("event_name", extra={"data": {...}})`."""
import contextlib
import datetime as dt
import json
import logging
import logging.handlers
import sys
from pathlib import Path


class JsonFormatter(logging.Formatter):
    def format(self, record):
        entry = {"ts": dt.datetime.fromtimestamp(record.created, dt.timezone.utc).isoformat(timespec="seconds"),
                 "level": record.levelname, "event": record.getMessage(), **getattr(record, "data", {})}
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False, default=str)


@contextlib.contextmanager
def configured(root):
    """Log to <root>/logs/agent.jsonl (rotated) and to stderr when there is one (pythonw has none)."""
    logger = logging.getLogger("agent")
    path = Path(root) / "logs" / "agent.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    handlers = [logging.handlers.RotatingFileHandler(path, maxBytes=5_000_000, backupCount=3, encoding="utf-8")]
    if sys.stderr and not logger.handlers:
        handlers.append(logging.StreamHandler())
    level = logger.level
    logger.setLevel(logging.INFO)
    for handler in handlers:
        handler.setFormatter(JsonFormatter())
        logger.addHandler(handler)
    try:
        yield logger
    finally:
        for handler in handlers:
            logger.removeHandler(handler)
            handler.close()
        logger.setLevel(level)
