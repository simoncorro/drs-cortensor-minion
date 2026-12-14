"""Resilient wrapper around `openminion.Agent` (the SDK has no class called OpenMinion).

    adapter = CortensorAdapter("data/minion", telemetry=SDKTelemetry("SDK_FEEDBACK.md"))
    step = adapter.run("prompt", label="plan")      # StepResult
    adapter.checkpoints.save("run-1", state)        # atomic, crash-safe
    adapter.close()

What it adds on top of Agent.run (which is synchronous and has no retry of its own):
  * isolation: OPENMINION_HOME / OPENMINION_DATA_ROOT point inside `state_dir` and the SDK gets its own
    openminion.json, so its SQLite DB, sessions, identity and memory never touch ~ or this project's data/;
  * resilience: core.resilience.ProviderChain (exponential backoff with jitter + circuit breaker);
  * a hard deadline per call (core.watchdog) in case the SDK hangs past its own timeout;
  * every call goes through SDKTelemetry, so faults land in SDK_FEEDBACK.md;
  * CheckpointStore: one atomically written JSON file per run (core.store.atomic_write_json).
"""
import json
import logging
import os
import random
import contextlib
import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from core.resilience import AllProvidersFailed, ProviderChain
from core.store import atomic_write_json, load_json
from core.watchdog import Watchdog

from .sdk_telemetry import SDKTelemetry, inspect_agent_result

log = logging.getLogger("cortensor_adapter")

AGENT_ID = "minion"
# ProviderError and TurnTimeoutError are RuntimeErrors; the watchdog raises TimeoutError. ValueError
# (AgentOutputValidationError) is deliberately NOT retried here: the orchestrator repairs it with feedback.
# sqlite3.Error: the SDK lets a raw sqlite3.OperationalError("database is locked") escape (SDK_FEEDBACK #8).
RETRYABLE = (RuntimeError, OSError, TimeoutError, sqlite3.Error)
MAX_PROMPT_CHARS = 200_000
LONE_SURROGATE = re.compile("[\ud800-\udfff]")
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
ISOLATED_ENV = ("OPENMINION_HOME", "OPENMINION_DATA_ROOT", "OPENMINION_CONFIG_PATH")
PORTAL_HOST, PORTAL_MODEL = "api.cortensor.app", "oss-20b"
DEFAULT_INSTRUCTIONS = ("You are a careful assistant inside an autonomous agent. Answer with exactly what "
                        "the prompt asks for, as one JSON object, with no prose around it.")


@dataclass
class StepResult:
    text: str
    run_id: str = None
    thread_id: str = None
    session_id: str = None
    latency_ms: float = 0.0
    attempts: int = 1
    stats: dict = field(default_factory=dict)


class CheckpointStore:
    """One JSON file per run id. Saves are atomic (temp file + fsync + replace, previous copy kept as .bak)."""

    def __init__(self, folder):
        self.folder = Path(folder)

    def _path(self, run_id):
        if not RUN_ID.fullmatch(run_id or ""):
            raise ValueError(f"invalid run id {run_id!r}")
        return self.folder / f"{run_id}.json"

    def save(self, run_id, state):
        atomic_write_json(self._path(run_id), state)

    def load(self, run_id):
        data = load_json(self._path(run_id), None)
        return data if isinstance(data, dict) else None

    def open_runs(self):
        """Run ids whose checkpoint is not finished, so a restart knows what to resume."""
        found = []
        for path in sorted(self.folder.glob("*.json")):
            data = load_json(path, None)
            if isinstance(data, dict) and data.get("status") not in ("done", "failed"):
                found.append(path.stem)
        return found


def resolve_model(environ=None):
    """Model for the SDK config: CORTENSOR_MODEL, else the Portal model id when CORTENSOR_API_URL points at
    the Portal, else None (the SDK default, gpt-oss-20b, used by routers)."""
    environ = os.environ if environ is None else environ
    model = environ.get("CORTENSOR_MODEL", "").strip()
    if model:
        return model
    url = environ.get("CORTENSOR_API_URL", "").strip()
    return PORTAL_MODEL if urlsplit(url).hostname == PORTAL_HOST else None


def write_sdk_config(state_dir, base_url=None, model=None, timeout_seconds=300, session_id=1):
    """Create <state_dir>/openminion.json (only when its content changed) and the SDK home. Returns paths."""
    state_dir = Path(state_dir).resolve()
    home = state_dir / "home"
    (home / "data").mkdir(parents=True, exist_ok=True)
    provider = {"timeout_seconds": int(timeout_seconds), "session_id": int(session_id)}
    if base_url:
        provider["base_url"] = base_url
    if model:
        provider["model"] = model
    config = {"agents": {AGENT_ID: {"provider": "cortensor"}}, "providers": {"cortensor": provider},
              "storage": {"path": "state/openminion.db"}}
    path = state_dir / "openminion.json"
    try:
        same = json.loads(path.read_text("utf-8")) == config
    except (OSError, ValueError):
        same = False
    if not same:
        atomic_write_json(path, config)
    return {"home": home, "data": home / "data", "config": path}


class _EnvPatch:
    """Set process env vars and put the originals back on close (the SDK reads them at bootstrap)."""

    def __init__(self, values):
        self._old = {k: os.environ.get(k) for k in values}
        os.environ.update({k: str(v) for k, v in values.items()})

    def restore(self):
        for key, old in self._old.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old


@contextlib.contextmanager
def bootstrap_lock(path, timeout=120.0, poll=0.2):
    """Cross-process lock (released by the OS even if the holder is killed) around the SDK bootstrap.
    The SDK sets PRAGMA journal_mode=WAL before busy_timeout, so two processes booting on one state dir
    collide with 'database is locked' (SDK_FEEDBACK #11). Serialising the bootstrap avoids it."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"could not get the SDK bootstrap lock {path} in {timeout:g}s")
                time.sleep(poll)
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        handle.close()


def sanitize_prompt(prompt, max_chars=MAX_PROMPT_CHARS):
    """Make a prompt safe for the SDK. Empty text is rejected here (ValueError, never retried: the SDK would
    reject it with TurnRequestError after burning every retry); NUL bytes are dropped; lone surrogates, which
    make the SDK raise a raw UnicodeEncodeError (SDK_FEEDBACK #9), become U+FFFD; oversize input is cut."""
    if not isinstance(prompt, str):
        raise ValueError(f"prompt must be a str, got {type(prompt).__name__}")
    clean = LONE_SURROGATE.sub("\ufffd", prompt.replace("\x00", ""))
    if not clean.strip():
        raise ValueError("prompt must not be empty")
    if len(clean) > max_chars:
        log.warning("prompt truncated from %d to %d chars", len(clean), max_chars)
        clean = clean[:max_chars]
    return clean


def _default_agent_factory(config_path, instructions):
    from openminion import Agent  # imported late: dry-run and unit tests never need the SDK
    return Agent(instructions=instructions, config_path=str(config_path), agent_id=AGENT_ID)


class CortensorAdapter:
    def __init__(self, state_dir, telemetry=None, agent_factory=None, instructions=DEFAULT_INSTRUCTIONS,
                 timeout=120.0, watchdog_buffer=15.0, failure_threshold=3, cooldown=60.0, base=1.0, cap=30.0,
                 sleep=time.sleep, clock=time.monotonic, rng=random, base_url=None, model=None, session_id=1,
                 on_switch=None, isolate=True):
        self.state_dir = Path(state_dir)
        self.telemetry = telemetry or SDKTelemetry(self.state_dir / "SDK_FEEDBACK.md")
        self.timeout, self.watchdog_buffer, self.instructions = timeout, watchdog_buffer, instructions
        self._factory = agent_factory or _default_agent_factory
        self._agent = None
        self._warm = False
        self._env = None
        self._watchdog = Watchdog(max_abandoned=2)
        self.calls = self.retries = 0
        self.checkpoints = CheckpointStore(self.state_dir / "checkpoints")
        self.config_path = None
        if isolate:
            paths = write_sdk_config(self.state_dir, base_url, model or resolve_model(),
                                     timeout + watchdog_buffer, session_id)
            self.config_path = paths["config"]
            self._env = _EnvPatch({"OPENMINION_HOME": paths["home"], "OPENMINION_DATA_ROOT": paths["data"],
                                   "OPENMINION_CONFIG_PATH": paths["config"]})
        self._chain = ProviderChain([("cortensor", self._attempt)], failure_threshold=failure_threshold,
                                    cooldown=cooldown, base=base, cap=cap, retry_on=RETRYABLE, sleep=sleep,
                                    clock=clock, rng=rng, on_switch=on_switch)

    # ------------------------------------------------------------------ internals
    def _get_agent(self):
        if self._agent is None:
            self._agent = self._factory(self.config_path, self.instructions)
        return self._agent

    def _warm_up(self, agent):
        """Agent builds its runtime (~15 SQLite files, ~3 s) lazily inside the first run(), which would eat the
        first call's deadline. There is no public warm-up, so use the SDK's own bootstrap hook when it exists."""
        boot = getattr(agent, "_ensure_runtime", None)
        if not self._warm and callable(boot):
            with bootstrap_lock(self.state_dir / "bootstrap.lock"):
                self.telemetry.observe("Agent._ensure_runtime", boot, params={"config_path": str(self.config_path)})
        self._warm = True

    def _attempt(self, prompt, label, timeout, session_id):
        agent = self._get_agent()
        self._warm_up(agent)
        self.calls += 1
        params = {"label": label, "prompt": prompt, "timeout_seconds": timeout, "session_id": session_id}

        def call():
            kwargs = {"timeout_seconds": timeout}
            if session_id:
                kwargs["session_id"] = session_id
            return self._watchdog.run(lambda: agent.run(prompt, **kwargs), timeout + self.watchdog_buffer)

        return self.telemetry.observe("Agent.run", call, params=params, validate=inspect_agent_result)

    # ------------------------------------------------------------------ public API
    def run(self, prompt, label="step", timeout=None, session_id=None):
        """One resilient SDK call. Raises AllProvidersFailed when retries and the breaker are exhausted;
        ValueError subclasses (output validation) propagate at once so the caller can repair them."""
        prompt = sanitize_prompt(prompt)
        timeout = self.timeout if timeout is None else timeout
        started = time.perf_counter()
        before = self.calls
        result = self._chain.call(prompt, label, timeout, session_id)
        attempts = self.calls - before
        self.retries += max(0, attempts - 1)
        return StepResult(text=result.text, run_id=getattr(result, "run_id", None),
                          thread_id=getattr(result, "thread_id", None), session_id=getattr(result, "session_id", None),
                          latency_ms=(time.perf_counter() - started) * 1000, attempts=attempts,
                          stats=dict(getattr(result, "stats", None) or {}))

    def close(self):
        agent, self._agent, self._warm = self._agent, None, False
        try:
            if agent is not None and hasattr(agent, "close"):
                agent.close()
        except Exception as err:  # noqa: BLE001 - closing must not mask the real result
            self.telemetry.record("Agent.close", {}, 0, "runtime_error", err)
        finally:
            if self._env:
                self._env.restore()
                self._env = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


__all__ = ["AllProvidersFailed", "CheckpointStore", "CortensorAdapter", "StepResult", "bootstrap_lock", "sanitize_prompt", "write_sdk_config"]
