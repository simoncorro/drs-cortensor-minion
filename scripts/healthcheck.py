"""Report whether the daemons are alive and their last cycle was good.

  python scripts/healthcheck.py                 print status, exit 0 healthy / 1 not
  python scripts/healthcheck.py --daemon        keep writing data/health.json, alert new errors by Telegram
  python scripts/healthcheck.py --check-config  only validate the configuration
"""
import argparse
import json
import re
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import load_settings  # noqa: E402
from core.source_monitor import TIMEOUT, is_running, load_json, run_loop, save_json  # noqa: E402

DAEMONS = ("watcher", "source_monitor")


def status(settings, name):
    data = settings.root / "data"
    pid, beat = data / f"{name}.pid", load_json(data / f"{name}.heartbeat.json", None)
    running = is_running(pid)
    # a cycle may sit in retries on top of the pause between cycles; each source can take a minute
    limit = settings.poll_seconds * 3 + 60
    if name == "source_monitor":
        limit += 60 * len(settings.source_urls)
    age, problem = None, None
    if not running:
        problem = "not running"
    else:
        started = pid.stat().st_mtime
        if beat and beat["ts"] >= started:
            age = time.time() - beat["ts"]
            problem = "stalled" if age > limit else beat["error"]
        elif time.time() - started > limit:  # the old heartbeat is from a previous run
            problem = "stalled"
    return {"name": name, "healthy": age is not None and not problem, "running": running,
            "last_cycle_age_s": None if age is None else round(age), "error": problem}


def report(settings):
    checks = [status(settings, name) for name in DAEMONS]
    return {"healthy": all(c["healthy"] for c in checks), "checks": checks}


def send_telegram(settings, text):
    body = json.dumps({"chat_id": settings.telegram_chat_id, "text": text}).encode()
    request = urllib.request.Request(f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage",
                                     data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=TIMEOUT):
        pass


def cycle(settings, notify=send_telegram):
    data = settings.root / "data"
    health = report(settings)
    save_json(data / "health.json", health)
    notified = load_json(data / "notified.json", {})
    messages = []
    for check in load_json(data / "health.json", health)["checks"]:
        name, error = check["name"], check["error"]
        if not error:
            if check["healthy"]:
                notified.pop(name, None)  # recovered: the same error later is new again
            continue
        if notified.get(name) == error:
            continue
        messages.append(f"UNHEALTHY {name}: {error}")
        if settings.telegram_bot_token and settings.telegram_chat_id:
            safe = re.sub(r"\?[^\s:]+", "?...", error)  # query strings may carry keys
            try:
                notify(settings, f"[{settings.root.name}] {name}: {safe}"[:3500])
            except Exception as err:  # not recorded, so the next cycle retries
                # type only: the exception text can contain the URL with the token
                messages.append(f"Telegram failed: {type(err).__name__}")
                continue
        notified[name] = error
    save_json(data / "notified.json", notified)
    return messages


def main(argv=None):
    parser = argparse.ArgumentParser(prog="healthcheck")
    parser.add_argument("--daemon", action="store_true")
    parser.add_argument("--check-config", action="store_true")
    args = parser.parse_args(argv)
    settings = load_settings()
    if args.check_config:
        return 0
    if args.daemon:
        return run_loop("healthcheck", lambda: cycle(settings), settings)
    health = report(settings)
    print(json.dumps(health, indent=2))
    return 0 if health["healthy"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
