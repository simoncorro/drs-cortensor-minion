"""Offline stand-in for `openminion.Agent`: realistic AgentRunResult-shaped replies, no quota, no network.

It understands the [[TASK:...]] markers of src.orchestrator and answers with valid JSON. `faults` is a
list consumed one per call, to rehearse recovery: "provider" and "timeout" raise errors named like the
SDK's (ProviderError / TurnTimeoutError, so telemetry classifies them the same way), "badjson" returns
prose without JSON, "malformed" returns an empty body, "wrong_id" answers for the wrong subtask, and
None / "ok" behaves normally.
"""
import json
import re
import time
from dataclasses import dataclass, field

MARK = re.compile(r"\[\[TASK:(plan|subtask|synthesis)(?::([\w-]+))?\]\]")


class ProviderError(RuntimeError):
    """Named like openminion's ProviderError on purpose (telemetry classifies by name)."""


class TurnTimeoutError(RuntimeError):
    """Named like openminion's TurnTimeoutError on purpose."""


@dataclass
class FakeResult:
    text: str
    output: str = ""
    raw: dict = field(default_factory=dict)
    run_id: str = "dry-run"
    run_state: str = "completed"
    session_id: str = "dry-session"
    thread_id: str = "dry-thread"
    id: str = None
    metadata: dict = field(default_factory=dict)
    stats: dict = field(default_factory=dict)


def _line(prompt, name):
    found = re.search(rf"^{name}: (.*)$", prompt, re.M)
    return found.group(1).strip() if found else ""


class FakeAgent:
    def __init__(self, faults=(), latency=0.0, sleep=time.sleep):
        self.faults, self.latency, self._sleep = list(faults), latency, sleep
        self.calls, self.closed = [], False

    def _plan(self, goal):
        topic = goal[:80]
        return {"subtasks": [
            {"id": "t1", "title": "Collect the key facts", "depends_on": [],
             "instruction": f"List the verifiable facts needed to address: {topic}"},
            {"id": "t2", "title": "Identify risks and unknowns", "depends_on": [],
             "instruction": f"Identify what could invalidate a conclusion about: {topic}"},
            {"id": "t3", "title": "Draw a conclusion", "depends_on": ["t1", "t2"],
             "instruction": f"Combine the facts and the risks into a conclusion for: {topic}"}]}

    def _subtask(self, prompt, sid, wrong_id=False):
        title = _line(prompt, "SUBTASK") or sid
        goal = _line(prompt, "GOAL")[:100]
        return {"subtask_id": "t9" if wrong_id else sid,
                "answer": f"[simulated] {title}: analysis of '{goal}' completed with checkable statements ({sid}).",
                "confidence": 0.82, "evidence": [f"simulated-source-{sid}", "simulated-cross-check"]}

    def _report(self, prompt):
        ids = [i for i in _line(prompt, "SUBTASK_IDS").split(",") if i]
        return {"summary": f"[simulated] {len(ids)} verified subtasks support the conclusion for the goal.",
                "findings": [{"subtask_id": i, "claim": f"Subtask {i} verified in the simulation"} for i in ids],
                "confidence": 0.8}

    def run(self, message, **kwargs):
        self.calls.append({"message": message, **kwargs})
        if self.latency:
            self._sleep(self.latency)
        fault = self.faults.pop(0) if self.faults else None
        if fault == "provider":
            raise ProviderError("simulated node failure: no miners answered the task")
        if fault == "timeout":
            raise TurnTimeoutError("simulated turn timeout")
        kind, sid = (m.groups() if (m := MARK.search(message)) else ("plan", None))
        if fault == "malformed":
            text = ""
        elif fault == "badjson":
            text = "Sure! Here is my analysis, but I forgot the JSON format."
        else:
            body = (self._plan(_line(message, "GOAL")) if kind == "plan" else
                    self._subtask(message, sid, fault == "wrong_id") if kind == "subtask" else self._report(message))
            text = "Here is the result:\n```json\n" + json.dumps(body) + "\n```"
        n = len(self.calls)
        return FakeResult(text=text, output=text, raw={"body": text}, run_id=f"dry-run-{n}", id=f"dry-{n}",
                          stats={"simulated": True, "latency_ms": int(self.latency * 1000)})

    def close(self):
        self.closed = True


CHAOS_FAULTS = ("provider", "timeout", None, "badjson", None, None, "wrong_id", "malformed")
