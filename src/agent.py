"""Main flow: python -m src.agent "goal" [--dry-run] [--chaos]

  python -m src.agent "Assess whether X is viable"      real run through the SDK (Cortensor node needed)
  python -m src.agent "..." --dry-run                   simulated SDK replies: no quota, no network, nothing
                                                        written outside a temp folder (unless --state-dir)
  python -m src.agent "..." --dry-run --chaos           also injects node failures / malformed replies to
                                                        rehearse recovery (see src.dry_run.CHAOS_FAULTS)

Exit codes: 0 done, 1 failed, 2 paused (rerun the same command to resume from the checkpoint).
Telegram alerts use TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID from .env (via core.notify); in --dry-run they
are printed, never sent.
"""
import argparse
import json
import logging
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from core import notify as telegram

from .cortensor_adapter import CortensorAdapter
from .dry_run import CHAOS_FAULTS, FakeAgent
from .orchestrator import Orchestrator
from .sdk_telemetry import SDKTelemetry

ROOT = Path(__file__).resolve().parent.parent
STATUS_EXIT = {"done": 0, "failed": 1, "paused": 2}
log = logging.getLogger("agent")


def load_sdk_env(root=ROOT, environ=None):
    """Export CORTENSOR_* from .env: the SDK reads only the process environment, never a .env file.
    Real environment variables win over the file. Returns the names that were loaded."""
    environ = os.environ if environ is None else environ
    try:
        from dotenv import dotenv_values
        values = dotenv_values(Path(root) / ".env", encoding="utf-8-sig")
    except ImportError:
        return []
    loaded = []
    for name, value in values.items():
        if name.startswith("CORTENSOR_") and (value or "").strip() and not environ.get(name, "").strip():
            environ[name] = value.strip()
            loaded.append(name)
    return loaded


def parse_args(argv=None):
    parser = argparse.ArgumentParser(prog="src.agent", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("goal", help="objective the agent must achieve")
    parser.add_argument("--dry-run", action="store_true", help="simulate SDK replies; no quota, no network")
    parser.add_argument("--chaos", action="store_true", help="with --dry-run: inject failures to test recovery")
    parser.add_argument("--state-dir", help="SDK-isolated state folder (default data/minion; temp in --dry-run)")
    parser.add_argument("--feedback", help="SDK_FEEDBACK.md path (default ./SDK_FEEDBACK.md; temp in --dry-run)")
    parser.add_argument("--run-id", help="explicit run id (default: derived from the goal, so reruns resume)")
    parser.add_argument("--max-subtasks", type=int, default=6)
    parser.add_argument("--timeout", type=float, default=120.0, help="seconds per SDK call")
    args = parser.parse_args(argv)
    if args.chaos and not args.dry_run:
        parser.error("--chaos only makes sense with --dry-run")
    return args


def build_notifier(dry_run, sent):
    """Callable(text). Dry-run: record + print. Live: Telegram if configured (needs a valid .env)."""
    if dry_run:
        def notify(text):
            sent.append(text)
            print(f"[telegram dry-run] {text}", file=sys.stderr)
        return notify
    try:
        from config.settings import load_settings
        settings = load_settings()
    except SystemExit as err:  # this agent does not need the other track's required variables
        log.warning("Telegram disabled: %s", str(err).splitlines()[0] if str(err) else "no settings")
        return lambda text: None
    if not telegram.configured(settings):
        return lambda text: None
    return lambda text: telegram.alert(settings, text)


def build(args, sent):
    """Wire adapter, telemetry, orchestrator. Returns (orchestrator, adapter, cleanup)."""
    tmp = tempfile.TemporaryDirectory(prefix="minion-dry-") if args.dry_run and not args.state_dir else None
    base = Path(args.state_dir) if args.state_dir else Path(tmp.name) if tmp else ROOT / "data" / "minion"
    feedback = Path(args.feedback) if args.feedback else (base / "SDK_FEEDBACK.md" if args.dry_run
                                                          else ROOT / "SDK_FEEDBACK.md")
    telemetry = SDKTelemetry(feedback)
    options = {"timeout": args.timeout}
    if args.dry_run:
        fake = FakeAgent(faults=CHAOS_FAULTS if args.chaos else ())
        adapter = CortensorAdapter(base, telemetry=telemetry, agent_factory=lambda *_: fake, isolate=False,
                                   sleep=lambda s: None, base=0.0, **options)
        recovery_wait = 0.0
    else:
        adapter = CortensorAdapter(base, telemetry=telemetry, **options)
        recovery_wait = 30.0
    orch = Orchestrator(adapter, telemetry, notify=build_notifier(args.dry_run, sent),
                        max_subtasks=args.max_subtasks, recovery_wait=recovery_wait,
                        sleep=(lambda s: None) if args.dry_run else time.sleep)
    return orch, adapter, (tmp.cleanup if tmp else (lambda: None)), telemetry


def install_shutdown_signals():
    """SIGTERM / Ctrl+Break must unwind like Ctrl+C so `finally` closes the SDK and the checkpoint is saved.
    On Windows an unhandled SIGBREAK kills the process with no cleanup. Returns an undo."""
    import signal
    import threading

    def handler(signum, frame):
        raise KeyboardInterrupt(signal.Signals(signum).name)

    previous = {}
    if threading.current_thread() is threading.main_thread():
        for name in ("SIGTERM", "SIGBREAK"):
            if (signum := getattr(signal, name, None)) is not None:
                previous[signum] = signal.signal(signum, handler)

    def undo():
        for signum, old in previous.items():
            signal.signal(signum, old)
    return undo


def main(argv=None):
    args = parse_args(argv)
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if not args.dry_run:
        load_sdk_env()
    sent = []
    orch, adapter, cleanup, telemetry = build(args, sent)
    undo_signals = install_shutdown_signals()
    try:
        state = orch.run(args.goal, run_id=args.run_id)
    except KeyboardInterrupt as err:  # SIGINT / SIGTERM / SIGBREAK: checkpoint already saved as "paused"
        logging.getLogger("agent").warning("interrupted (%s); checkpoint saved, rerun to resume", err)
        return 130
    finally:
        undo_signals()
        adapter.close()
    report = {"mode": "dry-run" if args.dry_run else "live", "run_id": state["run_id"],
              "status": state["status"], "subtasks": len(state["plan"]), "completed": len(state["results"]),
              "retries": adapter.retries, "sdk_faults": telemetry.summary(), "report": state["report"],
              "error": state["error"]}
    if args.dry_run:
        report["telegram_messages"] = len(sent)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    cleanup()
    return STATUS_EXIT.get(state["status"], 1)


if __name__ == "__main__":
    raise SystemExit(main())
