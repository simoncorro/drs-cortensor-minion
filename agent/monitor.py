"""Detect changes in HTTP/JSON endpoints and web pages and turn them into tasks.

The first sight of a URL is a baseline. After a change, poll() keeps offering a task for the latest version
until the next change; the runner's ledger is what makes it run once. If a URL changes again before its
task could run, only the newest version is offered.
"""
import asyncio
import datetime as dt
import hashlib
import json
import logging
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

from .client import NETWORK_ERRORS, HttpClient, HttpError, urllib_transport
from .guard import Task
from .state import read_json, write_json

log = logging.getLogger("agent")

REFUSALS = (401, 403, 451)  # the site said no: stop asking
SKIP_TAGS = {"head", "script", "style", "noscript", "nav", "footer", "svg", "iframe", "template"}
BLOCK_TAGS = {"p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "section", "article", "main",
              "ul", "ol", "br"}


class MonitorError(RuntimeError):
    pass


class _VisibleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skipping, self.parts = [], []

    def handle_starttag(self, tag, attrs):
        if tag in SKIP_TAGS:
            self.skipping.append(tag)
        elif tag in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.skipping:
            del self.skipping[len(self.skipping) - 1 - self.skipping[::-1].index(tag):]
        elif tag in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skipping:
            self.parts.append(re.sub(r"\s+", " ", data))


def _without(value, ignore):
    if isinstance(value, dict):
        return {k: _without(v, ignore) for k, v in value.items() if k not in ignore}
    if isinstance(value, list):
        return [_without(v, ignore) for v in value]
    return value


def _lines(text):
    return "\n".join(line for line in (" ".join(raw.split()) for raw in text.split("\n")) if line)


def normalize(data, content_type, ignore_keys=()):
    """Comparable text: canonical JSON, the visible text of HTML, or whitespace-collapsed text."""
    kind = content_type.lower()
    charset = re.search(r"charset=\"?([\w-]+)", kind)
    try:
        text = data.decode(charset.group(1) if charset else "utf-8-sig", "replace")
    except LookupError:
        text = data.decode("utf-8", "replace")
    head = text.lstrip()[:200].lower()
    if "json" in kind or head.startswith(("{", "[")):
        try:
            return json.dumps(_without(json.loads(text), set(ignore_keys)), sort_keys=True, ensure_ascii=False)
        except ValueError:
            pass
    if "html" in kind or head.startswith(("<!doctype html", "<html")):
        parser = _VisibleText()
        parser.feed(text)
        parser.close()
        return _lines("".join(parser.parts))
    return _lines(text)


def public_name(url):
    """The URL without credentials, query or fragment: safe for logs and the ledger."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc.rsplit('@', 1)[-1]}{parts.path}"


class Monitor:
    def __init__(self, urls, root, ignore_keys=(), limiter=None, transport=urllib_transport, sleep=asyncio.sleep,
                 clock=lambda: dt.datetime.now(dt.timezone.utc)):
        self.path = Path(root) / "data" / "monitor_state.json"
        self.ignore_keys, self.clock = tuple(ignore_keys), clock
        self.clients = {url: HttpClient(url, {"Accept": "*/*"}, transport=transport, sleep=sleep, limiter=limiter)
                        for url in dict.fromkeys(urls)}

    async def poll(self):
        """Check every URL once. Raises MonitorError only when all the requests made have failed."""
        state = read_json(self.path, {})
        tasks, asked, failed = [], 0, 0
        for url, client in self.clients.items():
            key = hashlib.sha256(url.encode()).hexdigest()[:16]
            entry = state.get(key, {})
            waiting = entry.get("notBefore") and self.clock() < dt.datetime.fromisoformat(entry["notBefore"])
            if not entry.get("blocked") and not waiting:
                asked += 1
                try:
                    entry = await self._check(client, entry)
                except (HttpError, *NETWORK_ERRORS) as err:
                    entry = self._failure(url, entry, err)
                    failed += not entry.get("blocked")  # a refusal is final, not a reason to back off
                state[key] = entry
                write_json(self.path, state)
            if entry.get("version") and not entry.get("blocked"):
                tasks.append(self._task(url, key, entry))
        if asked and failed == asked:
            raise MonitorError(f"all {failed} monitored requests failed")
        return tasks

    async def _check(self, client, entry):
        reply = await client.get()
        if not 200 <= reply.status < 300:
            hint = ": configure the final URL" if 300 <= reply.status < 400 else ""
            raise HttpError(f"HTTP {reply.status}{hint}", reply.status, reply.retry_after)
        kind = next((v for k, v in reply.headers.items() if k.lower() == "content-type"), "")
        text = normalize(reply.body, kind, self.ignore_keys)
        if not text:
            raise HttpError("no readable content", reply.status)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        entry = {k: v for k, v in entry.items() if k != "notBefore"}
        if not entry.get("sha256"):
            return {**entry, "sha256": digest, "version": 0}
        if entry["sha256"] == digest:
            return entry
        return {"sha256": digest, "previous": entry["sha256"], "version": entry["version"] + 1,
                "changedAt": self.clock().isoformat()}

    def _failure(self, url, entry, err):
        status = getattr(err, "status", None)
        detail = str(err) if isinstance(err, HttpError) else type(err).__name__  # may quote the full URL
        log.warning("monitor_failed", extra={"data": {"url": public_name(url), "error": detail,
                                                      "blocked": status in REFUSALS}})
        if status in REFUSALS:
            return {**entry, "blocked": detail}
        if getattr(err, "retry_after", None):
            return {**entry, "notBefore": (self.clock() + dt.timedelta(seconds=err.retry_after)).isoformat()}
        return entry

    def _task(self, url, key, entry):
        name = public_name(url)
        stamp = int(dt.datetime.fromisoformat(entry["changedAt"]).timestamp())
        payload = {"url": name, "sha256": entry["sha256"], "previous": entry["previous"],
                   "version": entry["version"], "changedAt": entry["changedAt"]}
        return Task(id=f"change-{key}-{entry['version']}-{stamp}", target=name, payload=payload)
