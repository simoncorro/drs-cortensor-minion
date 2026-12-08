"""python -m agent [--once] [--dry-run] [--resolve TASK_ID done|forget] [--root DIR]"""
import argparse
import asyncio
import logging
import os
from collections import Counter
from pathlib import Path

from . import app
from .config import Config, load_env
from .guard import Guard
from .logs import configured
from .runner import run_batch
from .state import AlreadyRunning, Ledger, single_instance
from .watcher import watch


def main(argv=None, environ=None):
    parser = argparse.ArgumentParser(prog="agent")
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    parser.add_argument("--dry-run", action="store_true", help="send nothing, whatever the config says")
    parser.add_argument("--resolve", nargs=2, metavar=("TASK_ID", "done|forget"))
    parser.add_argument("--root", default=".", help="directory holding .env, data/, logs/ and STOP")
    args = parser.parse_args(argv)
    root = Path(args.root)
    config = Config.from_env(load_env(root / ".env", os.environ if environ is None else environ))
    ledger_path = root / "data" / "ledger.json"

    with configured(root) as log:
        if args.resolve:
            task_id, outcome = args.resolve
            try:
                with single_instance(ledger_path.parent, "submit"):
                    Ledger(ledger_path).resolve(task_id, outcome)
            except (AlreadyRunning, KeyError, ValueError) as err:
                log.error("resolve_failed", extra={"data": {"task": task_id, "error": repr(err)}})
                return 1
            log.info("resolved", extra={"data": {"task": task_id, "outcome": outcome}})
            return 0

        collect, execute = app.setup(config, root)
        guard = Guard(config.limits, root)
        dry_run = config.dry_run or args.dry_run

        async def cycle():
            tasks = await collect()
            results = await run_batch(tasks, execute, Ledger(ledger_path), guard, dry_run=dry_run,
                                      max_attempts=config.max_attempts)
            counts = Counter()
            for item in results:
                outcome = "ready" if item.get("ready") else "skipped" if "skipped" in item else item["status"]
                counts[outcome] += 1
                level = (logging.WARNING if "error" in item else
                         logging.DEBUG if item.get("skipped") == "already done" else logging.INFO)
                log.log(level, "task_result", extra={"data": item})
            log.info("cycle_done", extra={"data": {"tasks": len(tasks), "dry_run": dry_run, **counts}})

        try:
            return asyncio.run(watch(cycle, root, config.interval, once=args.once))
        except KeyboardInterrupt:
            log.info("watcher_stopped", extra={"data": {"reason": "interrupted"}})
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
