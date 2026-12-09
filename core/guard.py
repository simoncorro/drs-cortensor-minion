"""Nothing is sent unless it passes check() and History.reserve()."""
import contextlib
import hashlib
import json
import math
import sqlite3
import unicodedata
from pathlib import Path


class Rejected(ValueError):
    pass


def _normal(text):
    return " ".join(unicodedata.normalize("NFKC", text).split()).casefold()


def payload(cand):
    """Exactly what gets sent. The duplicate hash is computed from this and nothing else."""
    return {"market": cand["market"].strip(), "note": cand.get("note", ""),
            "links": list(dict.fromkeys(link.strip() for link in cand.get("links", [])))}


def fingerprint(cand):
    data = payload(cand)
    content = [_normal(data["market"]), _normal(data["note"]),
               sorted({link.rstrip("/") for link in data["links"]})]
    return hashlib.sha256(json.dumps(content).encode()).hexdigest()


def _number(cand, name):
    value = cand.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise Rejected(f"{name} must be a finite number, got {value!r}")
    return value


def check(cand, min_impact):
    if not isinstance(cand, dict):
        raise Rejected("candidate must be a JSON object")
    market, note, links = cand.get("market"), cand.get("note", ""), cand.get("links", [])
    if not isinstance(market, str) or not market.strip():
        raise Rejected("market is empty")
    if not isinstance(note, str) or not isinstance(links, list) or not all(isinstance(x, str) for x in links):
        raise Rejected("note must be text and links a list of text")
    if not note.strip() and not links:
        raise Rejected("nothing to send: no note and no links")
    if cand.get("files"):
        raise Rejected("attachments are not supported by this template; they would be silently dropped")
    _number(cand, "expected_value")
    if _number(cand, "impact") < min_impact:
        raise Rejected(f"impact {cand['impact']} is below the minimum {min_impact}")


class History:
    """SQLite log of every attempt. States: pending, sent, unknown, rejected.

    Only 'rejected' (the server clearly refused) frees the content to be sent again.
    """

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS attempts "
                       "(id INTEGER PRIMARY KEY, hash TEXT, market TEXT, ts REAL, state TEXT)")

    @contextlib.contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=8, isolation_level=None)
        try:
            yield db
        finally:
            db.close()  # an open transaction is rolled back

    def sends(self):
        """(market, timestamp, state) of every attempt."""
        with self._db() as db:
            return db.execute("SELECT market, ts, state FROM attempts ORDER BY id").fetchall()

    def is_duplicate(self, digest, db=None):
        if db is None:
            with self._db() as own:
                return self.is_duplicate(digest, own)
        query = "SELECT 1 FROM attempts WHERE hash = ? AND state != 'rejected'"
        return db.execute(query, (digest,)).fetchone() is not None

    def reserve(self, cand, now, limiter=None):
        """Check duplicates and quotas and record the attempt in one transaction, before sending."""
        digest, market = fingerprint(cand), _normal(cand["market"])
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if self.is_duplicate(digest, db):
                raise Rejected("duplicate: this content was already sent or its outcome is unknown")
            if limiter:
                limiter.check(db.execute("SELECT market, ts, state FROM attempts").fetchall(), market, now)
            row = db.execute("INSERT INTO attempts (hash, market, ts, state) VALUES (?, ?, ?, 'pending')",
                             (digest, market, now.timestamp())).lastrowid
            db.execute("COMMIT")
        return row

    def mark(self, row, state):
        with self._db() as db:
            db.execute("UPDATE attempts SET state = ? WHERE id = ?", (state, row))
