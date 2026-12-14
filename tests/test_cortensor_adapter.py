import json
import logging
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock

from core.resilience import AllProvidersFailed
from src.cortensor_adapter import CheckpointStore, CortensorAdapter, write_sdk_config
from src.sdk_telemetry import SDKTelemetry

for name in ("resilience", "sdk_telemetry", "cortensor_adapter"):
    logging.getLogger(name).addHandler(logging.NullHandler())
    logging.getLogger(name).propagate = False


class ProviderError(RuntimeError):
    pass


class AgentOutputValidationError(ValueError):
    pass


def reply(text="ok", **kw):
    return SimpleNamespace(text=text, raw={"body": text}, run_id="r1", thread_id="th1", session_id="s1",
                           run_state="completed", stats={"tokens": 5}, **kw)


class Scripted:
    """Mock of openminion.Agent: replays outcomes (exceptions are raised), records calls."""

    def __init__(self, *outcomes):
        self.outcomes, self.calls, self.closed = list(outcomes), [], False

    def run(self, message, **kwargs):
        self.calls.append((message, kwargs))
        out = self.outcomes[min(len(self.calls), len(self.outcomes)) - 1]
        if isinstance(out, BaseException):
            raise out
        return out

    def close(self):
        self.closed = True


class AdapterCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.telemetry = SDKTelemetry(self.tmp / "fb.md", version="t")
        self.sleeps = []

    def adapter(self, agent, **kw):
        kw.setdefault("isolate", False)
        kw.setdefault("failure_threshold", 3)
        kw.setdefault("base", 1.0)
        ad = CortensorAdapter(self.tmp / "state", telemetry=self.telemetry, agent_factory=lambda *_: agent,
                              sleep=self.sleeps.append, rng=SimpleNamespace(uniform=lambda a, b: b), **kw)
        self.addCleanup(ad.close)
        return ad

    def feedback(self):
        path = self.tmp / "fb.md"
        return path.read_text("utf-8") if path.exists() else ""


class Calls(AdapterCase):
    def test_success_returns_a_step_result_and_passes_timeout_and_session(self):
        agent = Scripted(reply("hello"))
        step = self.adapter(agent, timeout=30).run("prompt", label="plan", session_id="abc")
        self.assertEqual((step.text, step.run_id, step.thread_id, step.attempts), ("hello", "r1", "th1", 1))
        self.assertEqual(step.stats, {"tokens": 5})
        self.assertEqual(agent.calls[0], ("prompt", {"timeout_seconds": 30, "session_id": "abc"}))
        self.assertEqual(self.feedback(), "")

    def test_session_id_is_omitted_when_not_given(self):
        agent = Scripted(reply())
        self.adapter(agent).run("p")
        self.assertNotIn("session_id", agent.calls[0][1])

    def test_transient_errors_are_retried_with_exponential_backoff(self):
        agent = Scripted(ProviderError("a"), ProviderError("b"), reply("fine"))
        ad = self.adapter(agent)
        step = ad.run("p")
        self.assertEqual((step.text, step.attempts, ad.retries), ("fine", 3, 2))
        self.assertEqual(self.sleeps, [1.0, 2.0])  # rng returns the upper bound: base * 2**attempt
        self.assertEqual(self.feedback().count("· provider_error"), 2)

    def test_exhausted_retries_raise_all_providers_failed_and_are_all_recorded(self):
        agent = Scripted(ProviderError("down"))
        with self.assertRaises(AllProvidersFailed):
            self.adapter(agent).run("p")
        self.assertEqual(len(agent.calls), 3)
        self.assertEqual(self.feedback().count("· provider_error"), 3)

    def test_open_circuit_probes_once_instead_of_hammering_the_node(self):
        agent = Scripted(ProviderError("down"))
        ad = self.adapter(agent, cooldown=3600)
        with self.assertRaises(AllProvidersFailed):
            ad.run("p")
        with self.assertRaises(AllProvidersFailed):
            ad.run("p")
        self.assertEqual(len(agent.calls), 4)  # 3 attempts, then a single probe

    def test_circuit_closes_when_the_probe_succeeds(self):
        agent = Scripted(ProviderError("1"), ProviderError("2"), ProviderError("3"), reply("back"))
        ad = self.adapter(agent, cooldown=3600)
        with self.assertRaises(AllProvidersFailed):
            ad.run("p")
        self.assertEqual(ad.run("p").text, "back")

    def test_output_validation_errors_are_not_retried_but_are_recorded(self):
        agent = Scripted(AgentOutputValidationError("bad shape"))
        with self.assertRaises(AgentOutputValidationError):
            self.adapter(agent).run("p")
        self.assertEqual(len(agent.calls), 1)
        self.assertIn("output_validation", self.feedback())

    def test_empty_body_is_a_malformed_response_that_gets_retried(self):
        agent = Scripted(reply(""), reply("now fine"))
        step = self.adapter(agent).run("p")
        self.assertEqual((step.text, step.attempts), ("now fine", 2))
        self.assertIn("malformed_response", self.feedback())

    def test_failed_run_state_without_exception_is_flagged(self):
        bad = reply("text")
        bad.run_state = "failed"
        agent = Scripted(bad, reply("ok"))
        self.assertEqual(self.adapter(agent).run("p").text, "ok")
        self.assertIn("run_state is 'failed'", self.feedback())

    def test_a_hung_sdk_call_is_abandoned_by_the_watchdog(self):
        release = threading.Event()
        self.addCleanup(release.set)

        class Hang(Scripted):
            def run(self, message, **kwargs):
                release.wait(5)
                return reply()

        with self.assertRaises(AllProvidersFailed) as ctx:
            self.adapter(Hang(), timeout=0.05, watchdog_buffer=0.05, failure_threshold=1).run("p")
        self.assertIn("aborted", str(ctx.exception))
        self.assertIn("· timeout", self.feedback())

    def test_secrets_never_reach_the_feedback_file(self):
        agent = Scripted(ProviderError("x"))
        with self.assertRaises(AllProvidersFailed):
            self.adapter(agent, failure_threshold=1).run("use Bearer abcdefghijklmnop12345 now")
        self.assertNotIn("abcdefghijklmnop12345", self.feedback())

    def test_close_closes_the_agent_and_a_failing_close_is_recorded_not_raised(self):
        agent = Scripted(reply())
        ad = self.adapter(agent)
        ad.run("p")
        ad.close()
        self.assertTrue(agent.closed)

        class BadClose(Scripted):
            def close(self):
                raise OSError("db locked")
        ad2 = self.adapter(BadClose(reply()))
        ad2.run("p")
        ad2.close()
        self.assertIn("Agent.close", self.feedback())


class Isolation(AdapterCase):
    def test_sdk_state_is_confined_to_state_dir_and_env_is_restored(self):
        keep = {k: os.environ.get(k) for k in ("OPENMINION_HOME", "OPENMINION_DATA_ROOT", "OPENMINION_CONFIG_PATH")}
        ad = CortensorAdapter(self.tmp / "state", telemetry=self.telemetry, agent_factory=lambda *_: Scripted(reply()),
                              base_url="http://127.0.0.1:9999/api/v2/completions", session_id=7)
        state = (self.tmp / "state").resolve()
        self.assertEqual(Path(os.environ["OPENMINION_HOME"]), state / "home")
        self.assertEqual(Path(os.environ["OPENMINION_DATA_ROOT"]), state / "home" / "data")
        config = json.loads((state / "openminion.json").read_text("utf-8"))
        self.assertEqual(config["agents"]["minion"]["provider"], "cortensor")
        self.assertEqual(config["providers"]["cortensor"]["session_id"], 7)
        self.assertEqual(config["providers"]["cortensor"]["base_url"], "http://127.0.0.1:9999/api/v2/completions")
        ad.close()
        self.assertEqual({k: os.environ.get(k) for k in keep}, keep)

    def test_agent_factory_receives_the_isolated_config_path(self):
        seen = []
        ad = CortensorAdapter(self.tmp / "state", telemetry=self.telemetry,
                              agent_factory=lambda path, instructions: seen.append((path, instructions)) or Scripted(reply()))
        self.addCleanup(ad.close)
        ad.run("p")
        self.assertEqual(seen[0][0], (self.tmp / "state").resolve() / "openminion.json")
        self.assertIn("JSON", seen[0][1])

    def test_config_is_rewritten_only_when_it_changes(self):
        write_sdk_config(self.tmp / "s")
        path = self.tmp / "s" / "openminion.json"
        os.utime(path, (1, 1))
        write_sdk_config(self.tmp / "s")
        self.assertEqual(path.stat().st_mtime, 1)
        write_sdk_config(self.tmp / "s", session_id=2)
        self.assertNotEqual(path.stat().st_mtime, 1)

    def test_default_factory_builds_openminion_agent_and_warms_the_runtime_once(self):
        built = []

        class FakeSDKAgent(Scripted):
            def __init__(self, **kwargs):
                super().__init__(reply("sdk"))
                built.append(kwargs)
                self.boots = 0

            def _ensure_runtime(self):
                self.boots += 1

        module = ModuleType("openminion")
        module.Agent = FakeSDKAgent
        with mock.patch.dict(sys.modules, {"openminion": module}):
            ad = CortensorAdapter(self.tmp / "state", telemetry=self.telemetry)
            self.addCleanup(ad.close)
            self.assertEqual(ad.run("p").text, "sdk")
            ad.run("p")
            agent = ad._agent
        self.assertEqual(agent.boots, 1)
        self.assertEqual(built[0]["agent_id"], "minion")
        self.assertTrue(built[0]["config_path"].endswith("openminion.json"))


class Checkpoints(AdapterCase):
    def store(self):
        return CheckpointStore(self.tmp / "cp")

    def test_roundtrip_and_missing(self):
        s = self.store()
        self.assertIsNone(s.load("nope"))
        s.save("run-1", {"status": "running", "n": 1})
        self.assertEqual(s.load("run-1"), {"status": "running", "n": 1})

    def test_saves_are_atomic_and_leave_no_temp_files(self):
        s = self.store()
        for i in range(3):
            s.save("run-1", {"i": i})
        names = sorted(p.name for p in (self.tmp / "cp").iterdir())
        self.assertEqual(names, ["run-1.json", "run-1.json.bak"])
        self.assertFalse([n for n in names if n.endswith(".tmp")])

    def test_a_failed_save_keeps_the_previous_checkpoint(self):
        s = self.store()
        s.save("run-1", {"ok": True})
        with self.assertRaises(TypeError):
            s.save("run-1", {"bad": object()})
        self.assertEqual(s.load("run-1"), {"ok": True})

    def test_corrupt_checkpoint_falls_back_to_the_backup(self):
        s = self.store()
        s.save("run-1", {"v": 1})
        s.save("run-1", {"v": 2})
        (self.tmp / "cp" / "run-1.json").write_text("{broken", "utf-8")
        self.assertEqual(s.load("run-1"), {"v": 1})

    def test_unsafe_run_ids_are_rejected(self):
        for bad in ("../x", "a/b", "", "a b", "x" * 80):
            with self.assertRaises(ValueError):
                self.store().save(bad, {})

    def test_open_runs_lists_only_unfinished_ones(self):
        s = self.store()
        s.save("a", {"status": "paused"})
        s.save("b", {"status": "done"})
        s.save("c", {"status": "failed"})
        s.save("d", {"status": "running"})
        self.assertEqual(s.open_runs(), ["a", "d"])


class ModelSelection(unittest.TestCase):
    PORTAL = "https://api.cortensor.app/v1"

    def configured_model(self, env, **kwargs):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, env, clear=True):
            adapter = CortensorAdapter(tmp, **kwargs)
            try:
                config = json.loads(adapter.config_path.read_text("utf-8"))
            finally:
                adapter.close()
        return config["providers"]["cortensor"].get("model")

    def test_env_variable_selects_the_model(self):
        self.assertEqual(self.configured_model({"CORTENSOR_MODEL": " my-model "}), "my-model")

    def test_env_variable_wins_over_the_portal_fallback(self):
        env = {"CORTENSOR_MODEL": "gemma4", "CORTENSOR_API_URL": self.PORTAL}
        self.assertEqual(self.configured_model(env), "gemma4")

    def test_portal_url_falls_back_to_the_portal_model_id(self):
        self.assertEqual(self.configured_model({"CORTENSOR_API_URL": self.PORTAL}), "oss-20b")

    def test_router_url_keeps_the_sdk_default_model(self):
        for env in ({}, {"CORTENSOR_API_URL": "http://127.0.0.1:5010/api/v1/completions"}):
            self.assertIsNone(self.configured_model(env))

    def test_explicit_argument_wins_over_the_environment(self):
        self.assertEqual(self.configured_model({"CORTENSOR_MODEL": "env"}, model="arg"), "arg")


if __name__ == "__main__":
    unittest.main()
