"""Review, then send.

  python -m core.runner          review: inbox/*.json  ->  candidates/*.json (nothing is sent)
  python -m core.runner --dry-run  simulate everything with fake responses; writes and sends nothing
  python -m core.runner --live   sends what is in candidates/ and moves it to candidates/sent/

A file named STOP in the project folder blocks every send.
"""
import argparse
import datetime as dt
import json
import logging
import sys
import urllib.error
import urllib.request
from pathlib import Path

from config.settings import load_settings

from .guard import History, Rejected, check, fingerprint, payload
from .priority import Limiter, order
from .schema import PAYLOAD_SCHEMA, SchemaError
from .source_monitor import TIMEOUT, AlreadyRunning, PidLock

# The server clearly did not take the submission. Anything else (409, 5xx, timeout) stays blocked.
REFUSED = (400, 401, 403, 404, 413, 415, 422, 429)
HALT = (401, 403, 429)
log = logging.getLogger("runner")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # never forward the API key somewhere else


def send(settings, body, key):
    """One POST, never retried here. Adapt headers and body to each hackathon's API."""
    request = urllib.request.Request(
        settings.submit_url, data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": f"Bearer {settings.api_key}", "Content-Type": "application/json",
                 "Idempotency-Key": key})
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=TIMEOUT) as response:
            return response.status
    except urllib.error.HTTPError as err:
        return err.code


def _load(settings, folder):
    """Return (queue ordered by expected value, results for the files that were rejected)."""
    queue, skipped = [], []
    for path in sorted((settings.root / folder).glob("*.json")):
        try:
            cand = json.loads(path.read_text("utf-8-sig"))
            check(cand, settings.min_impact)
        except (OSError, ValueError) as err:  # Rejected and bad JSON are ValueError
            skipped.append({"candidate": path.stem, "skipped": str(err)})
            continue
        queue.append({**cand, "id": str(cand.get("id") or path.stem), "_path": path})
    return order(queue), skipped


def _schema_problem(cand):
    """Why the payload we would send is invalid, or None. Logged, never raised: the run goes on."""
    try:
        PAYLOAD_SCHEMA.validate(payload(cand))
    except SchemaError as err:
        log.warning("discarded %s: invalid payload: %s", cand["id"], err)
        return f"invalid payload: {err}"
    return None


def _parts(settings):
    return (History(settings.root / "data" / "history.db"),
            Limiter(settings.max_per_hour, settings.max_per_market))


def dry_run(settings, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    history, limiter = _parts(settings)
    queue, results = _load(settings, "inbox")
    planned, seen = history.sends(), set()
    out = settings.root / "candidates"
    for cand in queue:
        if problem := _schema_problem(cand):
            results.append({"candidate": cand["id"], "skipped": problem})
            continue
        digest, market = fingerprint(cand), " ".join(cand["market"].split()).casefold()
        try:
            if digest in seen or history.is_duplicate(digest):
                raise Rejected("duplicate: already sent or repeated in this batch")
            limiter.check(planned, market, now)
        except Rejected as err:
            results.append({"candidate": cand["id"], "skipped": str(err)})
            continue
        seen.add(digest)
        planned.append((market, now.timestamp(), "pending"))
        out.mkdir(exist_ok=True)
        review = {**payload(cand), "id": cand["id"], "impact": cand["impact"],
                  "expected_value": cand["expected_value"]}
        target = out / f"{digest[:16]}.json"
        target.write_text(json.dumps(review, indent=2, ensure_ascii=False), "utf-8")
        results.append({"candidate": cand["id"], "ready": True, "file": str(target)})
    return results


def live(settings, send=send, now=None):
    history, limiter = _parts(settings)
    try:
        with PidLock(settings.root / "data" / "runner.pid"):
            queue, results = _load(settings, "candidates")
            for cand in queue:
                out = {"candidate": cand["id"]}
                results.append(out)
                if (settings.root / "STOP").exists():
                    out["skipped"] = "STOP file present"
                    break
                if problem := _schema_problem(cand):  # before reserving: no quota, no history entry
                    out["skipped"] = problem
                    continue
                try:
                    row = history.reserve(cand, now or dt.datetime.now(dt.timezone.utc), limiter)
                except Rejected as err:
                    out["skipped"] = str(err)
                    continue
                try:
                    status = send(settings, payload(cand), fingerprint(cand))
                except Exception as err:  # it may have arrived: keep it blocked
                    history.mark(row, "unknown")
                    out["error"] = f"unconfirmed send, check by hand: {type(err).__name__}: {err}"
                    continue
                out["http"] = status
                if 200 <= status < 300:
                    history.mark(row, "sent")
                    done = settings.root / "candidates" / "sent"
                    done.mkdir(exist_ok=True)
                    cand["_path"].replace(done / cand["_path"].name)
                else:
                    history.mark(row, "rejected" if status in REFUSED else "unknown")
                    out["error"] = f"HTTP {status}"
                    if status in HALT:
                        break
            return results
    except AlreadyRunning:
        return [{"skipped": "another live run is in progress"}]


def parse_args(argv=None):
    parser = argparse.ArgumentParser(prog="core.runner", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="really send")
    mode.add_argument("--dry-run", action="store_true",
                      help="simulate the whole flow with fake responses: no network, nothing real is written")
    parser.add_argument("--fixtures", help="JSON file with simulated responses (only with --dry-run)")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    settings = load_settings()
    if args.dry_run:
        from . import simulate
        logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
        fixtures = json.loads(Path(args.fixtures).read_text("utf-8")) if args.fixtures else None
        report = simulate.run(settings, fixtures=fixtures)
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 1 if report["summary"]["errors"] else 0
    results = live(settings) if args.live else dry_run(settings)
    print(json.dumps({"mode": "LIVE" if args.live else "review", "results": results}, indent=2,
                     ensure_ascii=False))
    return 1 if any("error" in r for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
