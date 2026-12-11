"""Autonomous orchestrator of verifiable tasks.

    state = Orchestrator(adapter, telemetry, notify=print).run("Compare X and Y for Z")

1. PLAN      the goal is split into 2..N subtasks (unique ids, dependencies, no cycles);
2. EXECUTE   each subtask runs through the adapter in dependency order; its answer must pass the schema
             and consistency checks (right id, confidence in range and above a floor, evidence present, not
             an echo of the instruction, not a copy of an earlier answer) BEFORE the next one starts. A
             rejected answer is re-asked with the exact problems (up to `max_repairs` times) and logged in
             SDK_FEEDBACK.md as output_validation;
3. SYNTHESIZE a final report whose findings must reference every completed subtask and nothing else.

Recovery: the full state is saved atomically after every step. The default run id is derived from the goal,
so starting the same goal again resumes where it stopped (a finished run is returned as is). When the node
is unreachable (AllProvidersFailed) the run is marked "paused", waits `recovery_wait` seconds and retries,
up to `max_pauses` times; after that it returns "paused" with the checkpoint intact. A subtask that cannot
produce a valid answer ends the run as "failed": unverified data is never passed on.
"""
import json
import logging
import time
from datetime import datetime, timezone

from pydantic import BaseModel, Field, ValidationError

from core.resilience import AllProvidersFailed
from core.store import digest

log = logging.getLogger("orchestrator")


class StepFailed(RuntimeError):
    """A step could not produce a valid answer even after repair attempts."""


class Invalid(ValueError):
    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


class SubtaskSpec(BaseModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,15}$")
    title: str = Field(min_length=3, max_length=120)
    instruction: str = Field(min_length=10, max_length=1500)
    depends_on: list[str] = Field(default_factory=list)


class Plan(BaseModel):
    subtasks: list[SubtaskSpec] = Field(min_length=2)


class SubtaskOutput(BaseModel):
    subtask_id: str
    answer: str = Field(min_length=20)
    confidence: float = Field(ge=0, le=1)
    evidence: list[str] = Field(min_length=1)


class Finding(BaseModel):
    subtask_id: str
    claim: str = Field(min_length=5)


class Report(BaseModel):
    summary: str = Field(min_length=20)
    findings: list[Finding] = Field(min_length=1)
    confidence: float = Field(ge=0, le=1)


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def extract_json(text):
    """First JSON object found in `text` (models often wrap it in prose or code fences)."""
    decoder = json.JSONDecoder()
    for start, char in enumerate(text or ""):
        if char == "{":
            try:
                value, _ = decoder.raw_decode(text[start:])
            except ValueError:
                continue
            if isinstance(value, dict):
                return value
    raise Invalid(["reply contains no JSON object"])


def _parse(model, text):
    data = extract_json(text)
    try:
        return model.model_validate(data)
    except ValidationError as err:
        raise Invalid(f"{'.'.join(map(str, e['loc'])) or 'reply'}: {e['msg']}" for e in err.errors()) from err


def check_plan(plan, max_subtasks):
    problems, ids = [], [s.id for s in plan.subtasks]
    if len(ids) > max_subtasks:
        problems.append(f"{len(ids)} subtasks, at most {max_subtasks} allowed")
    if len(set(ids)) != len(ids):
        problems.append("subtask ids are not unique")
    for spec in plan.subtasks:
        for dep in spec.depends_on:
            if dep not in ids:
                problems.append(f"{spec.id} depends on unknown subtask {dep!r}")
            if dep == spec.id:
                problems.append(f"{spec.id} depends on itself")
    if not problems and len(topological_order(plan.subtasks)) != len(ids):
        problems.append("dependencies contain a cycle")
    if problems:
        raise Invalid(problems)


def topological_order(specs):
    """Specs in an order where dependencies come first (plan order kept otherwise). Short if cyclic."""
    done, order, pending = set(), [], list(specs)
    while pending:
        ready = [s for s in pending if all(d in done for d in s.depends_on)]
        if not ready:
            break
        for spec in ready:
            order.append(spec)
            done.add(spec.id)
            pending.remove(spec)
    return order


def check_subtask(out, spec, previous, min_confidence):
    problems = []
    if out.subtask_id != spec.id:
        problems.append(f"subtask_id is {out.subtask_id!r}, expected {spec.id!r}")
    if out.confidence < min_confidence:
        problems.append(f"confidence {out.confidence} is below the minimum {min_confidence}")
    if any(not e.strip() for e in out.evidence):
        problems.append("evidence contains blank items")
    if out.answer.strip().lower() == spec.instruction.strip().lower():
        problems.append("answer just repeats the instruction")
    if digest(out.answer.strip().lower()) in {r["digest"] for r in previous.values()}:
        problems.append("answer is identical to the answer of another subtask")
    if problems:
        raise Invalid(problems)


def check_report(report, done_ids):
    problems, cited = [], [f.subtask_id for f in report.findings]
    problems += [f"finding cites unknown subtask {i!r}" for i in cited if i not in done_ids]
    problems += [f"subtask {i!r} is missing from the findings" for i in done_ids if i not in cited]
    if problems:
        raise Invalid(problems)


class Orchestrator:
    def __init__(self, adapter, telemetry, notify=None, max_subtasks=6, max_repairs=2, min_confidence=0.3,
                 recovery_wait=30.0, max_pauses=3, sleep=time.sleep, clock=now_iso):
        self.adapter, self.telemetry, self._notify = adapter, telemetry, notify
        self.max_subtasks, self.max_repairs, self.min_confidence = max_subtasks, max_repairs, min_confidence
        self.recovery_wait, self.max_pauses, self.sleep, self.clock = recovery_wait, max_pauses, sleep, clock

    # ------------------------------------------------------------------ helpers
    def notify(self, text):
        if self._notify:
            try:
                self._notify(text)
            except Exception:  # noqa: BLE001 - alerts must never stop the run
                log.exception("notify failed")

    def _save(self, state):
        state["updated"] = self.clock()
        self.adapter.checkpoints.save(state["run_id"], state)

    def _ask(self, label, prompt, parse):
        """Ask until `parse(text)` accepts the reply; re-ask with the exact problems. Returns (value, step)."""
        problems = []
        for _ in range(self.max_repairs + 1):
            full = prompt if not problems else (
                f"{prompt}\n\nYour previous reply was rejected: {'; '.join(problems)}.\n"
                "Reply again with ONE corrected JSON object and nothing else.")
            step = self.adapter.run(full, label=label)
            try:
                return parse(step.text), step
            except Invalid as err:
                problems = err.problems
                self.telemetry.record(f"orchestrator.validate[{label}]", {"prompt": full, "reply": step.text},
                                      step.latency_ms, "output_validation", detail="; ".join(problems))
        raise StepFailed(f"{label}: no valid answer after {self.max_repairs + 1} attempts ({'; '.join(problems)})")

    # ------------------------------------------------------------------ prompts
    def _plan_prompt(self, goal):
        return ("[[TASK:plan]]\nBreak the goal into 2 to %d independent, verifiable subtasks. Reply with ONE JSON "
                'object: {"subtasks": [{"id": "t1", "title": "...", "instruction": "...", "depends_on": []}]}. '
                "Ids are lowercase (t1, t2, ...) and depends_on lists ids of earlier subtasks.\nGOAL: %s"
                % (self.max_subtasks, goal))

    def _subtask_prompt(self, goal, spec, results):
        deps = "\n".join(f"- {d}: {results[d]['answer'][:600]}" for d in spec.depends_on if d in results)
        return (f"[[TASK:subtask:{spec.id}]]\nExecute ONE subtask of a larger goal. Reply with ONE JSON object: "
                f'{{"subtask_id": "{spec.id}", "answer": "...", "confidence": 0.0-1.0, "evidence": ["..."]}}. '
                f"Every answer needs at least one piece of evidence.\nGOAL: {goal}\nSUBTASK: {spec.title}\n"
                f"INSTRUCTION: {spec.instruction}\nDEPENDENCIES:\n{deps or '- none'}")

    def _report_prompt(self, goal, results):
        done = "\n".join(f"- {i}: {r['answer'][:500]}" for i, r in results.items())
        return ("[[TASK:synthesis]]\nWrite the final report. Reply with ONE JSON object: "
                '{"summary": "...", "findings": [{"subtask_id": "...", "claim": "..."}], "confidence": 0.0-1.0}. '
                f"Include exactly one finding per completed subtask.\nGOAL: {goal}\nSUBTASK_IDS: "
                f"{','.join(results)}\nRESULTS:\n{done}")

    # ------------------------------------------------------------------ steps
    def _advance(self, state):
        goal = state["goal"]
        if not state["plan"]:
            state["status"] = "planning"
            plan, step = self._ask("plan", self._plan_prompt(goal), self._parse_plan)
            state["plan"] = [s.model_dump() for s in plan.subtasks]
            self._save(state)
            self.notify(f"[{state['run_id']}] plan ready: {len(state['plan'])} subtasks")
        state["status"] = "running"
        specs = topological_order([SubtaskSpec(**s) for s in state["plan"]])
        for spec in specs:
            if spec.id in state["results"]:
                continue
            prompt = self._subtask_prompt(goal, spec, state["results"])
            parse = lambda text, spec=spec: self._parse_subtask(text, spec, state["results"])  # noqa: E731
            out, step = self._ask(f"subtask:{spec.id}", prompt, parse)
            state["results"][spec.id] = {**out.model_dump(), "digest": digest(out.answer.strip().lower()),
                                         "latency_ms": round(step.latency_ms, 1), "attempts": step.attempts,
                                         "sdk_run_id": step.run_id}
            self._save(state)
            log.info("subtask %s done (%d/%d)", spec.id, len(state["results"]), len(specs))
        if not state["report"]:
            ids = list(state["results"])
            report, _ = self._ask("synthesis", self._report_prompt(goal, state["results"]),
                                  lambda text: self._parse_report(text, ids))
            state["report"] = report.model_dump()
        state["status"] = "done"
        self._save(state)

    def _parse_plan(self, text):
        plan = _parse(Plan, text)
        check_plan(plan, self.max_subtasks)
        return plan

    def _parse_subtask(self, text, spec, previous):
        out = _parse(SubtaskOutput, text)
        check_subtask(out, spec, previous, self.min_confidence)
        return out

    @staticmethod
    def _parse_report(text, done_ids):
        report = _parse(Report, text)
        check_report(report, done_ids)
        return report

    # ------------------------------------------------------------------ main loop
    def run(self, goal, run_id=None):
        if not goal or not goal.strip():
            raise ValueError("goal must not be empty")
        run_id = run_id or "run-" + digest(goal.strip())[:12]
        state = self.adapter.checkpoints.load(run_id)
        if state and state.get("status") == "done":
            log.info("run %s already finished; returning the stored report", run_id)
            return state
        resumed = state is not None
        if state is None or state.get("goal") != goal.strip():
            state = {"run_id": run_id, "goal": goal.strip(), "status": "planning", "plan": [], "results": {},
                     "report": None, "error": "", "pauses": 0, "created": self.clock(), "updated": self.clock()}
        self.notify(f"[{run_id}] {'resumed' if resumed else 'started'}: {goal.strip()[:200]}"
                    + (f" ({len(state['results'])} subtasks already done)" if resumed else ""))
        pauses = 0
        try:
            while True:
                try:
                    self._advance(state)
                    break
                except AllProvidersFailed as err:
                    pauses += 1
                    state.update(status="paused", pauses=state["pauses"] + 1, error=str(err)[:500])
                    self._save(state)
                    if pauses > self.max_pauses:
                        self.notify(f"[{run_id}] PAUSED: node unreachable after {pauses} recovery rounds; "
                                    "checkpoint saved, rerun to resume")
                        return state
                    self.notify(f"[{run_id}] node failure ({str(err)[:150]}); retrying in {self.recovery_wait:g}s "
                                f"({pauses}/{self.max_pauses})")
                    self.sleep(self.recovery_wait)
                except StepFailed as err:
                    state.update(status="failed", error=str(err)[:500])
                    self._save(state)
                    self.notify(f"[{run_id}] FAILED: {state['error']}")
                    return state
        except BaseException:  # Ctrl-C, SystemExit, bugs: leave a resumable checkpoint, then propagate
            if state.get("status") not in ("done", "failed"):
                state["status"] = "paused"
                try:
                    self._save(state)
                except Exception:  # noqa: BLE001
                    log.exception("could not save the checkpoint while aborting")
            raise
        self.notify(f"[{run_id}] DONE: {state['report']['summary'][:300]} (confidence "
                    f"{state['report']['confidence']})")
        return state
