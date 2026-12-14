import contextlib
import io
import json
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src import agent
from src.dry_run import FakeAgent, ProviderError, TurnTimeoutError

for name in ("resilience", "sdk_telemetry", "cortensor_adapter", "orchestrator", "agent"):
    logging.getLogger(name).addHandler(logging.NullHandler())
    logging.getLogger(name).propagate = False

GOAL = "Evaluate the viability of a community garden"


def run_main(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = agent.main(list(argv))
    return code, json.loads(out.getvalue()), err.getvalue()


class DryRun(unittest.TestCase):
    def test_dry_run_completes_without_touching_the_project(self):
        project_files = {p for p in Path(agent.ROOT).iterdir()}
        code, report, err = run_main(GOAL, "--dry-run")
        self.assertEqual((code, report["status"], report["mode"]), (0, "done", "dry-run"))
        self.assertEqual((report["subtasks"], report["completed"], report["sdk_faults"]), (3, 3, {}))
        self.assertEqual({p for p in Path(agent.ROOT).iterdir()}, project_files)

    def test_dry_run_never_spends_quota_or_network(self):
        with mock.patch("src.agent.telegram.alert") as alert, mock.patch("urllib.request.urlopen") as urlopen, \
                mock.patch("src.cortensor_adapter._default_agent_factory") as real_sdk:
            code, report, _ = run_main(GOAL, "--dry-run")
        self.assertEqual(code, 0)
        for fake in (alert, urlopen, real_sdk):
            fake.assert_not_called()

    def test_telegram_messages_are_simulated_and_counted(self):
        _, report, err = run_main(GOAL, "--dry-run")
        self.assertGreaterEqual(report["telegram_messages"], 3)
        self.assertIn("[telegram dry-run]", err)
        self.assertIn("DONE", err)

    def test_chaos_injects_every_kind_of_fault_and_the_agent_still_finishes(self):
        with tempfile.TemporaryDirectory() as tmp:
            feedback = Path(tmp) / "fb.md"
            code, report, _ = run_main(GOAL, "--dry-run", "--chaos", "--feedback", str(feedback))
            body = feedback.read_text("utf-8")
        self.assertEqual((code, report["status"]), (0, "done"))
        for category in ("provider_error", "timeout", "output_validation", "malformed_response"):
            self.assertIn(category, report["sdk_faults"])
            self.assertIn(f"· {category}", body)
        self.assertGreater(report["retries"], 0)

    def test_state_dir_makes_dry_run_resumable_and_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = run_main(GOAL, "--dry-run", "--state-dir", tmp)
            second = run_main(GOAL, "--dry-run", "--state-dir", tmp)
            self.assertTrue(list((Path(tmp) / "checkpoints").glob("run-*.json")))
        self.assertEqual(first[1]["report"], second[1]["report"])
        self.assertEqual(first[1]["run_id"], second[1]["run_id"])

    def test_exit_codes_map_status(self):
        self.assertEqual(agent.STATUS_EXIT, {"done": 0, "failed": 1, "paused": 2})

    def test_chaos_requires_dry_run_and_a_goal_is_required(self):
        for argv in ([GOAL, "--chaos"], []):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
                agent.parse_args(argv)
            self.assertEqual(ctx.exception.code, 2)


class SdkEnv(unittest.TestCase):
    def test_loads_only_cortensor_vars_and_real_env_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".env").write_text(
                "CORTENSOR_API_URL=https://node.example/api\nCORTENSOR_API_KEY=file\nAPI_KEY=other\nCORTENSOR_SESSION_ID=\n", "utf-8")
            env = {"CORTENSOR_API_KEY": "real"}
            loaded = agent.load_sdk_env(tmp, env)
        self.assertEqual(loaded, ["CORTENSOR_API_URL"])
        self.assertEqual(env, {"CORTENSOR_API_KEY": "real", "CORTENSOR_API_URL": "https://node.example/api"})

    def test_missing_env_file_is_fine(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(agent.load_sdk_env(tmp, {}), [])

    def test_dry_run_never_loads_sdk_env(self):
        with mock.patch("src.agent.load_sdk_env") as load:
            run_main(GOAL, "--dry-run")
        load.assert_not_called()


class Notifier(unittest.TestCase):
    def test_dry_run_notifier_records_and_does_not_send(self):
        sent = []
        with mock.patch("src.agent.telegram.alert") as alert, contextlib.redirect_stderr(io.StringIO()):
            agent.build_notifier(True, sent)("hello")
        self.assertEqual(sent, ["hello"])
        alert.assert_not_called()

    def test_live_telegram_needs_only_its_own_two_variables(self):
        """No API_KEY / SUBMIT_URL / MARKETS_URL / SOURCE_URLS: those belong to the core/ daemons."""
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".env").write_text("TELEGRAM_BOT_TOKEN=t\nTELEGRAM_CHAT_ID=c\n", "utf-8")
            with mock.patch("src.agent.telegram.alert") as alert:
                agent.build_notifier(False, [], root=tmp, environ={})("hello")
        settings, text = alert.call_args.args
        self.assertEqual((settings.telegram_bot_token, settings.telegram_chat_id, text), ("t", "c", "hello"))

    def test_live_real_environment_wins_over_env_file_for_telegram(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".env").write_text("TELEGRAM_BOT_TOKEN=file\nTELEGRAM_CHAT_ID=c\n", "utf-8")
            with mock.patch("src.agent.telegram.alert") as alert:
                agent.build_notifier(False, [], root=tmp, environ={"TELEGRAM_BOT_TOKEN": "real"})("hello")
        self.assertEqual(alert.call_args.args[0].telegram_bot_token, "real")

    def test_live_without_both_telegram_credentials_is_silent(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch("src.agent.telegram.alert") as alert:
            for environ in ({}, {"TELEGRAM_BOT_TOKEN": "t"}, {"TELEGRAM_CHAT_ID": "c"}):
                agent.build_notifier(False, [], root=tmp, environ=environ)("hello")
        alert.assert_not_called()


class RecoveryWait(unittest.TestCase):
    def test_live_recovery_wait_sleeps_in_short_slices_so_ctrl_break_is_not_delayed(self):
        """On Windows SIGBREAK does not wake time.sleep: one 30 s sleep delayed the shutdown by 30 s."""
        with tempfile.TemporaryDirectory() as tmp:
            args = agent.parse_args([GOAL, "--state-dir", tmp, "--feedback", str(Path(tmp) / "fb.md")])
            with mock.patch.dict(os.environ, {}), mock.patch("src.agent.build_notifier", return_value=None):
                orch, adapter, _, _ = agent.build(args, [])
                try:
                    with mock.patch("time.sleep") as sleep:
                        orch.sleep(orch.recovery_wait)
                finally:
                    adapter.close()
        slices = [call.args[0] for call in sleep.call_args_list]
        self.assertLessEqual(max(slices), 0.5)
        self.assertAlmostEqual(sum(slices), 30.0)


class FakeSDK(unittest.TestCase):
    def test_replies_look_like_agent_run_results(self):
        result = FakeAgent().run("[[TASK:plan]]\nGOAL: grow tomatoes")
        for attr in ("text", "output", "raw", "run_id", "run_state", "session_id", "thread_id", "metadata", "stats"):
            self.assertTrue(hasattr(result, attr), attr)
        self.assertEqual(result.run_state, "completed")
        self.assertEqual(len(json.loads(result.text.split("```json\n")[1].split("\n```")[0])["subtasks"]), 3)

    def test_fault_scripts_raise_sdk_named_errors_and_are_consumed_in_order(self):
        fake = FakeAgent(faults=["provider", "timeout", None])
        with self.assertRaises(ProviderError):
            fake.run("x")
        with self.assertRaises(TurnTimeoutError):
            fake.run("x")
        self.assertTrue(fake.run("[[TASK:plan]]\nGOAL: g").text)
        self.assertEqual(len(fake.calls), 3)

    def test_malformed_and_unparseable_faults(self):
        self.assertEqual(FakeAgent(faults=["malformed"]).run("x").text, "")
        self.assertNotIn("{", FakeAgent(faults=["badjson"]).run("x").text)

    def test_close_is_recorded(self):
        fake = FakeAgent()
        fake.close()
        self.assertTrue(fake.closed)


if __name__ == "__main__":
    unittest.main()
