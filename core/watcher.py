"""Alert on new markets. Public JSON only, no AI calls, never sends anything.

Usage: python -m core.watcher [--once]
"""
import argparse
import json

from config.settings import load_settings

from .source_monitor import fetch, load_json, run_loop, save_json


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
    ids = market_ids(fetch(settings.markets_url))
    save_json(path, sorted(set(ids) | set(seen or [])))
    return [] if seen is None else [f"NEW MARKET {i}" for i in ids if i not in seen]


def main(argv=None):
    parser = argparse.ArgumentParser(prog="core.watcher")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    settings = load_settings()
    return run_loop("watcher", lambda: cycle(settings), settings, args.once)


if __name__ == "__main__":
    raise SystemExit(main())
