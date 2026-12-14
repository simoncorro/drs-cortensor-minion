"""Records every SDK failure or oddity in SDK_FEEDBACK.md, ready to attach to a bug report.

    telemetry = SDKTelemetry("SDK_FEEDBACK.md")
    result = telemetry.observe("Agent.run", lambda: agent.run(prompt), params={"prompt": prompt},
                               validate=inspect_agent_result)

observe() times the call, appends an entry on any exception (then re-raises it unchanged) and also when
`validate` reports problems with a *successful* answer (then raises MalformedResponse, a RuntimeError, so
the caller's retry logic treats it like any other transient SDK fault). Entries carry a UTC timestamp, the
method, sanitized parameters, latency in ms, a failure category and the traceback. Writing the report can
never break the caller: I/O errors are logged and swallowed. Standard library only (the SDK is never
imported here, exceptions are classified by class name).
"""
import json
import logging
import os
import re
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("sdk_telemetry")

CATEGORIES = ("timeout", "provider_error", "output_validation", "malformed_response",
              "unexpected_behavior", "slow_response", "circuit_open", "runtime_error")
SECRET_KEY = re.compile(r"key|token|secret|password|passwd|authorization|credential|cookie", re.I)
SECRET_TEXT = re.compile(r"(bot\d{5,}:[\w-]{20,}|sk-[\w-]{16,}|Bearer\s+[\w.~+/=-]{12,})", re.I)
MAX_TEXT = 200          # longest string kept in params
MAX_TRACEBACK = 6000    # chars of traceback kept per entry
FAILED_STATES = {"failed", "error", "errored", "cancelled", "canceled", "timeout", "timed_out", "aborted"}

HEADER = """# SDK_FEEDBACK

Technical report on the behaviour of the `openminion` SDK observed by this agent. Entries below the
marker are appended automatically by `src/sdk_telemetry.py`: UTC timestamp, SDK method, sanitized
parameters, latency, failure category and traceback.

<!-- entries -->
"""


def _folder_pattern(folder):
    """Match `folder` however it was written: either slash, repr-doubled backslashes, any case."""
    parts = [re.escape(p) for p in re.split(r"[\\/]+", str(folder)) if p]
    lead = r"[\\/]+" if str(folder).startswith(("/", "\\")) else ""
    return re.compile(lead + r"[\\/]+".join(parts), re.I)


# Reports are published: local folders (and the user name in them) are replaced before anything is written.
LOCAL_FOLDERS = ((_folder_pattern(Path(__file__).resolve().parent.parent), "<project>"),
                 (_folder_pattern(Path.home()), "<home>"))


def redact_paths(text):
    for pattern, placeholder in LOCAL_FOLDERS:
        text = pattern.sub(placeholder, text)
    return text


class MalformedResponse(RuntimeError):
    """The SDK returned normally but the answer is unusable (empty, wrong shape, failed run_state)."""


def utc_now():
    return datetime.now(timezone.utc)


def classify(exc):
    """Failure category from the exception type name and message (never imports the SDK)."""
    names = {c.__name__ for c in type(exc).__mro__}
    text = str(exc).lower()
    if isinstance(exc, MalformedResponse) or "no canonical body" in text or "invalid result facts" in text:
        return "malformed_response"
    if "AgentOutputValidationError" in names:
        return "output_validation"
    if "TurnTimeoutError" in names or isinstance(exc, TimeoutError) or "timed out" in text:
        return "timeout"
    if "ProviderError" in names:
        return "provider_error"
    if "CircuitOpen" in names:
        return "circuit_open"
    return "runtime_error"


def sanitize(value, _key=""):
    """JSON-safe copy of `value` with secrets masked and long text cut (its length is kept)."""
    if _key and SECRET_KEY.search(_key):
        return "***"
    if isinstance(value, dict):
        return {str(k): sanitize(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [sanitize(v) for v in list(value)[:20]]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    text = redact_paths(SECRET_TEXT.sub("***", str(value)))
    return text if len(text) <= MAX_TEXT else f"{text[:MAX_TEXT]}... [{len(text)} chars]"


def inspect_agent_result(result):
    """Problems with an AgentRunResult-like object that did not raise. [] means it looks fine."""
    problems = []
    text = getattr(result, "text", None)
    if not isinstance(text, str):
        problems.append(f"result.text is {type(text).__name__}, expected str")
    elif not text.strip():
        problems.append("result.text is empty")
    if not isinstance(getattr(result, "raw", {}), dict):
        problems.append("result.raw is not a dict")
    state = str(getattr(result, "run_state", None) or "").lower()
    if state in FAILED_STATES:
        problems.append(f"run_state is {state!r} but no exception was raised")
    return problems


def _fence(text):
    return str(text).replace("```", "'''")


def _sdk_version():
    try:
        from importlib.metadata import version
        return version("openminion")
    except Exception:  # noqa: BLE001 - metadata missing must not matter
        return "unknown"


class SDKTelemetry:
    def __init__(self, path="SDK_FEEDBACK.md", slow_ms=120_000, clock=utc_now, version=None, on_record=None):
        self.path, self.slow_ms, self.clock = Path(path), slow_ms, clock
        self.version = version or _sdk_version()
        self.on_record = on_record  # optional callback(entry dict), e.g. to count or alert
        self.counts = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ recording
    def record(self, method, params=None, latency_ms=0.0, category="runtime_error", exc=None, detail=""):
        """Append one entry. Returns the entry dict (also when the file could not be written)."""
        if category not in CATEGORIES:
            category = "runtime_error"
        tb = ""
        if exc is not None:
            tb = redact_paths("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))[-MAX_TRACEBACK:]
        entry = {"timestamp": self.clock().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z", "method": method,
                 "params": sanitize(params or {}), "latency_ms": round(float(latency_ms), 1),
                 "category": category, "sdk_version": self.version,
                 "error": f"{type(exc).__name__}: {sanitize(str(exc))}" if exc is not None else "",
                 "detail": sanitize(detail) if detail else "", "traceback": tb}
        with self._lock:
            self.counts[category] = self.counts.get(category, 0) + 1
            try:
                self._append(self._render(entry))
            except OSError as err:  # reporting must never take the agent down
                log.warning("could not write %s: %s", self.path, type(err).__name__)
        if self.on_record:
            try:
                self.on_record(entry)
            except Exception:  # noqa: BLE001
                log.exception("on_record callback failed")
        return entry

    @staticmethod
    def _render(e):
        lines = [f"\n## {e['timestamp']} · `{e['method']}` · {e['category']}\n",
                 f"- **Latency:** {e['latency_ms']} ms", f"- **SDK version:** {e['sdk_version']}"]
        if e["error"]:
            lines.append(f"- **Error:** `{_fence(e['error'])}`")
        if e["detail"]:
            lines.append(f"- **Detail:** {_fence(e['detail'])}")
        lines.append("- **Params (sanitized):**\n\n```json\n"
                     + _fence(json.dumps(e["params"], ensure_ascii=False, indent=2, sort_keys=True)) + "\n```")
        if e["traceback"]:
            lines.append("\n<details><summary>Traceback</summary>\n\n```text\n" + _fence(e["traceback"])
                         + "\n```\n\n</details>")
        return "\n".join(lines) + "\n"

    def _append(self, text):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists() or self.path.stat().st_size == 0:
            text = HEADER + text
        with open(self.path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())

    # ------------------------------------------------------------------ instrumentation
    def observe(self, method, fn, params=None, validate=None):
        """Run fn(); record and re-raise any exception; flag unusable or very slow successful answers."""
        started = time.perf_counter()
        try:
            result = fn()
        except BaseException as exc:
            if isinstance(exc, Exception):  # KeyboardInterrupt/SystemExit are not SDK faults
                self.record(method, params, (time.perf_counter() - started) * 1000, classify(exc), exc)
            raise
        latency = (time.perf_counter() - started) * 1000
        problems = []
        if validate is not None:
            try:
                problems = validate(result)
            except Exception as err:  # noqa: BLE001 - a broken validator is itself a finding
                problems = [f"validator crashed: {type(err).__name__}: {err}"]
        if problems:
            err = MalformedResponse("; ".join(problems))
            self.record(method, params, latency, "malformed_response", err, detail="; ".join(problems))
            raise err
        if latency > self.slow_ms:
            self.record(method, params, latency, "slow_response",
                        detail=f"call took {latency / 1000:.1f}s (threshold {self.slow_ms / 1000:.0f}s)")
        return result

    def summary(self):
        return dict(self.counts)
