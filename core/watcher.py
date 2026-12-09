"""Alert on new markets. Public JSON only, no AI calls, never sends anything.

Usage: python -m core.watcher [--once]
"""
import argparse
import json

from config.settings import load_settings

from .source_monitor import fetch, load_json, run_loop, save_json

MAX_SEEN = 20_000  # old markets beyond this are forgotten, oldest first; the current response is never trimmed


def market_ids(body):
    """Accepts a list or {"markets": [...]}. An unexpected shape is an error, not an empty list."""
    data = json.loads(body)
    rows = data.get("markets") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise ValueError("markets response has no list; adapt core/watcher.py to this API")
    return [str(row.get("address") or row["id"]) for row in rows]


def cycle(settings, fetch=fetch):
    path = settings.root / "data" / "seen_markets.json"
    seen = load_json(path, None)  # first run only records the baseline
    ids = list(dict.fromkeys(market_ids(fetch(settings.markets_url))))
    old = seen if isinstance(seen, list) else []
    known, current = set(old), set(ids)
    older = [i for i in old if i not in current]  # oldest first
    room = max(0, MAX_SEEN - len(ids))
    save_json(path, (older[-room:] if room else []) + ids)
    return [] if seen is None else [f"NEW MARKET {i}" for i in ids if i not in known]


def main(argv=None):
    parser = argparse.ArgumentParser(prog="core.watcher")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    settings = load_settings()
    return run_loop("watcher", lambda: cycle(settings), settings, args.once)


if __name__ == "__main__":
    raise SystemExit(main())
