import contextlib
import hashlib
import io
import json
import logging
import sqlite3
import unittest
from unittest import mock

from core import runner, simulate
from core.guard import History
from tests.test_guard import NOW, Base


def snapshot(root):
    """{relative path: sha256 of content} of everything under root, to prove nothing was touched."""
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "dir"
            for p in sorted(root.rglob("*"))}


def no_network():
    boom = AssertionError("a real network request was attempted")
    return contextlib.ExitStack(), [mock.patch("urllib.request.urlopen", side_effect=boom),
                                    mock.patch("urllib.request.OpenerDirector.open", side_effect=boom),
                                    mock.patch("socket.socket.connect", side_effect=boom)]


class Sim(Base):
    def run_sim(self, **kw):
        stack, patches = no_network()
        with stack:
            for p in patches:
                stack.enter_context(p)
            return simulate.run(self.settings, now=NOW, **kw)


class SimulationIsSafe(Sim):
    def test_makes_no_network_request(self):
        self.draft("a")
        report = self.run_sim()
        self.assertEqual(report["send"][0]["http"], 200)

    def test_production_files_are_byte_identical_afterwards(self):
        self.draft("a")
        self.draft("b", "candidates", market="m2", note="other 2030-01-01")
        History(self.root / "data" / "history.db").reserve({"market": "old", "note": "x", "links": []}, NOW)
        (self.root / "data" / "seen_markets.json").write_text('["x"]', "utf-8")
        before = snapshot(self.root)
        self.run_sim()
        self.assertEqual(snapshot(self.root), before)

    def test_on_a_fresh_project_it_creates_nothing(self):
        self.draft("a")
        before = snapshot(self.root)
        self.run_sim()
        self.assertEqual(snapshot(self.root), before)
        self.assertFalse((self.root / "data").exists())
        self.assertFalse((self.root / "logs").exists())

    def test_sqlite_history_is_not_modified(self):
        history = History(self.root / "data" / "history.db")
        history.reserve({"market": "old", "note": "x", "links": []}, NOW)
        self.draft("a")
        self.run_sim()
        self.assertEqual(len(history.sends()), 1)


class SimulationRunsTheWholeFlow(Sim):
    def test_report_shows_context_decision_payload_and_what_would_be_sent(self):
        self.draft("a")
        report = self.run_sim()
        self.assertEqual(report["context"]["new_markets"], ["sim-new-1"])
        self.assertTrue(report["review"][0]["ready"])
        self.assertEqual(report["would_send"][0]["market"], "m1")
        self.assertEqual(report["summary"], {"ready": 1, "sent": 1, "skipped": 0, "errors": 0})

    def test_rules_still_apply_duplicates_of_real_history_are_skipped(self):
        self.draft("a")
        History(self.root / "data" / "history.db").reserve(
            {"market": "m1", "note": "Bill passed on 2030-01-01", "links": ["https://a.test/x"]}, NOW)
        report = self.run_sim()
        self.assertEqual(report["would_send"], [])
        self.assertIn("duplicate", report["review"][0]["skipped"])

    def test_invalid_payload_is_discarded_and_the_run_continues(self):
        self.draft("bad", links=[""], expected_value=99)
        self.draft("good", market="m2", note="fine 2030-01-01", expected_value=1)
        with self.assertLogs("runner", logging.WARNING):
            report = self.run_sim()
        self.assertEqual([p["market"] for p in report["would_send"]], ["m2"])
        self.assertEqual(report["summary"]["skipped"], 1)

    def test_fixtures_replace_the_simulated_responses(self):
        self.draft("a")
        self.draft("b", market="m2", note="second 2030-01-01", expected_value=1)
        fixtures = {"fetch": {self.settings.markets_url: json.dumps([{"id": "A"}, {"id": "B"}])},
                    "send_status": 429}
        report = self.run_sim(fixtures=fixtures)
        self.assertEqual(report["context"]["markets"], ["A", "B"])
        self.assertEqual(len(report["would_send"]), 1)  # 429 halts, exactly like the real runner
        self.assertEqual(report["summary"]["errors"], 1)

    def test_empty_inbox_is_a_valid_run(self):
        report = self.run_sim()
        self.assertEqual(report["summary"], {"ready": 0, "sent": 0, "skipped": 0, "errors": 0})


class Cli(Sim):
    def main(self, *argv):
        out = io.StringIO()
        with mock.patch.object(runner, "load_settings", return_value=self.settings), \
                contextlib.redirect_stdout(out):
            code = runner.main(list(argv))
        return code, json.loads(out.getvalue())

    def test_dry_run_flag_runs_the_simulation(self):
        self.draft("a")
        before = snapshot(self.root)
        code, printed = self.main("--dry-run")
        self.assertEqual((code, printed["mode"]), (0, "simulation"))
        self.assertEqual(snapshot(self.root), before)

    def test_dry_run_and_live_are_mutually_exclusive(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            runner.parse_args(["--dry-run", "--live"])

    def test_dry_run_never_calls_the_real_send(self):
        self.draft("a")
        with mock.patch.object(runner, "send", side_effect=AssertionError("real send")):
            self.main("--dry-run")

    def test_default_mode_is_unchanged_and_labelled_review(self):
        self.assertFalse(runner.parse_args([]).dry_run)
        self.assertFalse(runner.parse_args([]).live)
        _, printed = self.main()
        self.assertEqual(printed["mode"], "review")


if __name__ == "__main__":
    unittest.main()
