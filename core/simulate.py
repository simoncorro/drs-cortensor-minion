"""Full dry run in a sandbox: nothing real is contacted, nothing real is written.

Copies the project state (inbox, candidates, history.db, state files) into a temporary folder, runs
the real code there (read context -> rules -> payload + schema -> "send") with simulated responses,
and returns a report. Fixtures (JSON) override the simulated responses:

    {"fetch": {"<url>": "<body>"}, "send_status": 200}
"""
import contextlib
import dataclasses
import datetime as dt
import json
import shutil
import sqlite3
import tempfile
from pathlib import Path

from . import runner, source_monitor, watcher

DEFAULT_MARKETS = [{"id": "sim-new-1"}]
DEFAULT_PAGE = "<html><body>simulated page</body></html>"


def _copy_state(src, dst):
    for folder in ("inbox", "candidates"):
        if (src / folder).is_dir():
            shutil.copytree(src / folder, dst / folder)
    if (src / "STOP").exists():
        shutil.copyfile(src / "STOP", dst / "STOP")
    (dst / "data").mkdir()
    for name in ("seen_markets.json", "sources.json"):
        if (src / "data" / name).is_file():
            shutil.copyfile(src / "data" / name, dst / "data" / name)
    history = src / "data" / "history.db"
    if history.is_file():  # consistent snapshot, opened read-only: the real file is never touched
        with contextlib.closing(sqlite3.connect(f"{history.as_uri()}?mode=ro", uri=True)) as old, \
                contextlib.closing(sqlite3.connect(dst / "data" / "history.db")) as new:
            old.backup(new)


def _fake_fetch(settings, fixtures):
    bodies = {settings.markets_url: json.dumps(DEFAULT_MARKETS)}
    bodies.update(fixtures.get("fetch", {}))

    def fetch(url, *args, **kwargs):
        body = bodies.get(url, DEFAULT_PAGE)
        return body if isinstance(body, bytes) else str(body).encode()
    return fetch


def _context(sim, fetch):
    context = {"markets": [], "new_markets": [], "source_changes": [], "errors": []}
    seen = sim.root / "data" / "seen_markets.json"
    if not seen.exists():
        seen.write_text("[]", "utf-8")  # sandbox only: otherwise the first run is just a baseline
    try:
        context["markets"] = watcher.market_ids(fetch(sim.markets_url))
        context["new_markets"] = [m.removeprefix("NEW MARKET ") for m in watcher.cycle(sim, fetch)]
    except Exception as err:
        context["errors"].append(f"markets: {type(err).__name__}: {err}")
    try:
        context["source_changes"] = list(source_monitor.cycle(sim, fetch))
    except Exception as err:
        context["errors"].append(f"sources: {err}")
    return context


def run(settings, now=None, fixtures=None):
    fixtures = fixtures or {}
    now = now or dt.datetime.now(dt.timezone.utc)
    would_send = []

    def fake_send(_settings, body, _key):
        would_send.append(body)
        return fixtures.get("send_status", 200)

    with tempfile.TemporaryDirectory(prefix="drs-sim-") as tmp:
        box = Path(tmp)
        _copy_state(Path(settings.root), box)
        sim = dataclasses.replace(settings, root=box)
        context = _context(sim, _fake_fetch(settings, fixtures))
        review = runner.dry_run(sim, now)
        send = runner.live(sim, fake_send, now)

    results = review + send
    summary = {"ready": sum(bool(r.get("ready")) for r in review),
               "sent": sum(200 <= r.get("http", 0) < 300 for r in send),
               "skipped": sum("skipped" in r for r in results),
               "errors": sum("error" in r for r in results) + len(context["errors"])}
    return {"mode": "simulation", "context": context, "review": review, "send": send,
            "would_send": would_send, "summary": summary}
