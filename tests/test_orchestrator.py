import json
import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from core.store import digest
from src.cortensor_adapter import CortensorAdapter
from src.dry_run import FakeAgent
from src.orchestrator import (Invalid, Orchestrator, Plan, SubtaskOutput, SubtaskSpec, check_plan, check_report,
                              check_subtask, extract_json, topological_order, _parse)
from src.sdk_telemetry import SDKTelemetry

for name in ("resilience", "sdk_telemetry", "cortensor_adapter", "orchestrator"):
    logging.getLogger(name).addHandler(logging.NullHandler())
    logging.getLogger(name).propagate = False

GOAL = "Decide whether a small bakery should install solar panels"


def spec(id_, deps=(), instruction="Do the thing that is described here"):
    return SubtaskSpec(id=id_, title=f"Task {id_}", instruction=instruction, depends_on=list(deps))


def out(id_="t1", answer="A sufficiently long and distinct answer.", confidence=0.9, evidence=("src",)):
    return SubtaskOutput(subtask_id=id_, answer=answer, confidence=confidence, evidence=list(evidence))


class Env(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.telemetry = SDKTelemetry(self.tmp / "fb.md", version="t")
        self.sleeps, self.messages = [], []

    def build(self, agent, **kw):
        adapter = CortensorAdapter(self.tmp / "state", telemetry=self.telemetry, agent_factory=lambda *_: agent,
                                   isolate=False, sleep=lambda s: None, base=0.0, failure_threshold=2)
        self.addCleanup(adapter.close)
        opts = {"recovery_wait": 7.0, "sleep": self.sleeps.append, "notify": self.messages.append}
        opts.update(kw)
        return Orchestrator(adapter, self.telemetry, **opts)

    def feedback(self):
        path = self.tmp / "fb.md"
        return path.read_text("utf-8") if path.exists() else ""

    def stored(self, run_id):
        return json.loads((self.tmp / "state" / "checkpoints" / f"{run_id}.json").read_text("utf-8"))


class Parsing(unittest.TestCase):
    def test_extract_json_handles_prose_and_fences(self):
        self.assertEqual(extract_json('Sure!\n```json\n{"a": 1}\n```\nbye'), {"a": 1})
        self.assertEqual(extract_json('x { not json } {"b": {"c": 2}}'), {"b": {"c": 2}})

    def test_extract_json_rejects_replies_without_an_object(self):
        for text in ("", "no json here", "[1, 2]", "{broken"):
            with self.assertRaises(Invalid):
                extract_json(text)

    def test_schema_violations_list_every_field(self):
        with self.assertRaises(Invalid) as ctx:
            _parse(SubtaskOutput, '{"subtask_id": "t1", "answer": "short", "confidence": 3, "evidence": []}')
        joined = "; ".join(ctx.exception.problems)
        self.assertIn("answer", joined)
        self.assertIn("confidence", joined)
        self.assertIn("evidence", joined)


class PlanChecks(unittest.TestCase):
    def plan(self, *specs):
        return Plan(subtasks=list(specs))

    def test_valid_plan_and_order(self):
        plan = self.plan(spec("t3", ["t1", "t2"]), spec("t1"), spec("t2", ["t1"]))
        check_plan(plan, 6)
        self.assertEqual([s.id for s in topological_order(plan.subtasks)], ["t1", "t2", "t3"])

    def test_rejects_duplicates_unknown_and_self_dependencies_and_cycles(self):
        for plan, text in ((self.plan(spec("t1"), spec("t1")), "not unique"),
                           (self.plan(spec("t1"), spec("t2", ["zz"])), "unknown"),
                           (self.plan(spec("t1"), spec("t2", ["t2"])), "itself"),
                           (self.plan(spec("t1", ["t2"]), spec("t2", ["t1"])), "cycle")):
            with self.assertRaises(Invalid) as ctx:
                check_plan(plan, 6)
            self.assertIn(text, "; ".join(ctx.exception.problems))

    def test_rejects_too_many_subtasks(self):
        with self.assertRaises(Invalid):
            check_plan(self.plan(spec("t1"), spec("t2"), spec("t3")), 2)

    def test_schema_requires_two_subtasks_and_a_sane_id(self):
        with self.assertRaises(Invalid):
            _parse(Plan, json.dumps({"subtasks": [{"id": "t1", "title": "abc", "instruction": "x" * 20}]}))
        with self.assertRaises(Invalid):
            _parse(Plan, json.dumps({"subtasks": [{"id": "T 1", "title": "abc", "instruction": "x" * 20}] * 2}))


class OutputChecks(unittest.TestCase):
    def test_valid_output_passes(self):
        check_subtask(out(), spec("t1"), {}, 0.3)

    def test_rejections(self):
        s = spec("t1")
        cases = (("subtask_id", out("t2")), ("confidence", out(confidence=0.1)), ("blank", out(evidence=(" ",))),
                 ("repeats the instruction", out(answer=s.instruction)))
        for text, bad in cases:
            with self.assertRaises(Invalid) as ctx:
                check_subtask(bad, s, {}, 0.3)
            self.assertIn(text, "; ".join(ctx.exception.problems))

    def test_copying_another_subtasks_answer_is_rejected(self):
        first = out("t1")
        previous = {"t1": {"digest": digest(first.answer.strip().lower())}}
        with self.assertRaises(Invalid):
            check_subtask(out("t2", answer=first.answer.upper()), spec("t2"), previous, 0.3)

    def test_report_must_cover_exactly_the_completed_subtasks(self):
        from src.orchestrator import Report
        good = Report(summary="s" * 25, findings=[{"subtask_id": "t1", "claim": "claim one"},
                                                  {"subtask_id": "t2", "claim": "claim two"}], confidence=0.5)
        check_report(good, ["t1", "t2"])
        with self.assertRaises(Invalid) as ctx:
            check_report(good, ["t1", "t2", "t3"])
        self.assertIn("missing", "; ".join(ctx.exception.problems))
        with self.assertRaises(Invalid) as ctx:
            check_report(good, ["t1"])
        self.assertIn("unknown", "; ".join(ctx.exception.problems))


class Run(Env):
    def test_happy_path_validates_every_step_and_checkpoints(self):
        agent = FakeAgent()
        state = self.build(agent).run(GOAL)
        self.assertEqual(state["status"], "done")
        self.assertEqual(list(state["results"]), ["t1", "t2", "t3"])
        self.assertEqual(len(agent.calls), 5)  # plan + 3 subtasks + synthesis
        self.assertEqual({f["subtask_id"] for f in state["report"]["findings"]}, {"t1", "t2", "t3"})
        self.assertEqual(self.stored(state["run_id"])["status"], "done")
        self.assertEqual(self.feedback(), "")  # no SDK fault, no report entries
        self.assertTrue(any("started" in m for m in self.messages) and any("DONE" in m for m in self.messages))

    def test_dependencies_are_passed_to_dependent_subtasks(self):
        agent = FakeAgent()
        self.build(agent).run(GOAL)
        last_subtask = [c["message"] for c in agent.calls if "[[TASK:subtask:t3]]" in c["message"]][0]
        self.assertIn("- t1: [simulated]", last_subtask)
        self.assertIn("- t2: [simulated]", last_subtask)

    def test_invalid_answer_is_repaired_with_feedback_and_logged(self):
        agent = FakeAgent(faults=[None, "wrong_id"])  # plan ok, t1 answers for the wrong subtask
        state = self.build(agent).run(GOAL)
        self.assertEqual(state["status"], "done")
        repair = agent.calls[2]["message"]
        self.assertIn("previous reply was rejected", repair)
        self.assertIn("subtask_id", repair)
        self.assertIn("output_validation", self.feedback())
        self.assertIn("orchestrator.validate[subtask:t1]", self.feedback())

    def test_non_json_replies_are_repaired_too(self):
        state = self.build(FakeAgent(faults=["badjson"])).run(GOAL)
        self.assertEqual(state["status"], "done")
        self.assertIn("reply contains no JSON object", self.feedback())

    def test_a_subtask_that_never_validates_fails_the_run_and_nothing_after_it_runs(self):
        agent = FakeAgent(faults=[None] + ["wrong_id"] * 3)
        state = self.build(agent, max_repairs=2).run(GOAL)
        self.assertEqual(state["status"], "failed")
        self.assertIn("subtask:t1", state["error"])
        self.assertEqual(state["results"], {})
        self.assertEqual(len(agent.calls), 4)
        self.assertTrue(any("FAILED" in m for m in self.messages))
        self.assertEqual(self.stored(state["run_id"])["status"], "failed")

    def test_empty_goal_is_rejected(self):
        with self.assertRaises(ValueError):
            self.build(FakeAgent()).run("   ")

    def test_a_notifier_that_raises_cannot_stop_the_run(self):
        def broken(text):
            raise OSError("telegram down")
        self.assertEqual(self.build(FakeAgent(), notify=broken).run(GOAL)["status"], "done")


class Recovery(Env):
    def test_node_failure_pauses_waits_and_recovers_by_itself(self):
        agent = FakeAgent(faults=["provider", "provider"])  # first call: 2 attempts fail -> paused
        state = self.build(agent).run(GOAL)
        self.assertEqual(state["status"], "done")
        self.assertEqual(state["pauses"], 1)
        self.assertEqual(self.sleeps, [7.0])
        self.assertTrue(any("node failure" in m for m in self.messages))
        self.assertIn("provider_error", self.feedback())

    def test_gives_up_with_a_resumable_checkpoint_after_max_pauses(self):
        agent = FakeAgent(faults=["provider"] * 50)
        orch = self.build(agent, max_pauses=2)
        state = orch.run(GOAL)
        self.assertEqual(state["status"], "paused")
        self.assertEqual(self.sleeps, [7.0, 7.0])
        self.assertEqual(self.stored(state["run_id"])["status"], "paused")
        self.assertTrue(any("PAUSED" in m for m in self.messages))

    def test_rerun_resumes_without_redoing_finished_subtasks(self):
        first = FakeAgent(faults=[None, None, None, "provider", "provider"] + ["provider"] * 10)
        state = self.build(first, max_pauses=0).run(GOAL)  # plan, t1, t2 ok; t3 cannot be reached
        self.assertEqual(state["status"], "paused")
        self.assertEqual(list(state["results"]), ["t1", "t2"])
        second = FakeAgent()
        final = self.build(second).run(GOAL)
        self.assertEqual(final["status"], "done")
        self.assertEqual(len(second.calls), 2)  # only t3 and the synthesis were run again
        self.assertTrue(any("resumed" in m and "2 subtasks already done" in m for m in self.messages))

    def test_a_finished_run_is_returned_without_calling_the_sdk(self):
        self.build(FakeAgent()).run(GOAL)
        agent = FakeAgent()
        state = self.build(agent).run(GOAL)
        self.assertEqual((state["status"], len(agent.calls)), ("done", 0))

    def test_interruption_leaves_a_paused_checkpoint_and_propagates(self):
        class Interrupt(FakeAgent):
            def run(self, message, **kw):
                if len(self.calls) == 2:
                    raise KeyboardInterrupt
                return super().run(message, **kw)
        orch = self.build(Interrupt())
        with self.assertRaises(KeyboardInterrupt):
            orch.run(GOAL)
        run_id = "run-" + digest(GOAL)[:12]
        saved = self.stored(run_id)
        self.assertEqual(saved["status"], "paused")
        self.assertEqual(list(saved["results"]), ["t1"])
        final = self.build(FakeAgent()).run(GOAL)
        self.assertEqual(final["status"], "done")

    def test_explicit_run_ids_keep_runs_separate(self):
        agent = FakeAgent()
        orch = self.build(agent)
        orch.run(GOAL, run_id="alpha")
        orch.run(GOAL, run_id="beta")
        self.assertEqual(len(agent.calls), 10)
        self.assertEqual(self.build(FakeAgent()).adapter.checkpoints.open_runs(), [])


if __name__ == "__main__":
    unittest.main()
