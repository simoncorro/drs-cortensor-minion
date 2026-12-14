import logging
import re
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from src.sdk_telemetry import (MalformedResponse, SDKTelemetry, classify, inspect_agent_result, sanitize)

logging.getLogger("sdk_telemetry").addHandler(logging.NullHandler())
logging.getLogger("sdk_telemetry").propagate = False


class ProviderError(RuntimeError):
    pass


class TurnTimeoutError(RuntimeError):
    pass


class AgentOutputValidationError(ValueError):
    pass


def make(tmp, **kw):
    return SDKTelemetry(Path(tmp) / "SDK_FEEDBACK.md", version="9.9.9", **kw)


class TelemetryCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name

    def text(self, telemetry):
        return telemetry.path.read_text("utf-8")


class Classify(unittest.TestCase):
    def test_by_exception_type_name(self):
        self.assertEqual(classify(ProviderError("x")), "provider_error")
        self.assertEqual(classify(TurnTimeoutError("x")), "timeout")
        self.assertEqual(classify(TimeoutError("x")), "timeout")
        self.assertEqual(classify(AgentOutputValidationError("x")), "output_validation")
        self.assertEqual(classify(MalformedResponse("x")), "malformed_response")
        self.assertEqual(classify(ValueError("x")), "runtime_error")

    def test_sdk_runtime_errors_about_a_bad_body_are_malformed_responses(self):
        self.assertEqual(classify(RuntimeError("APIRuntime.run_turn() returned no canonical body")),
                         "malformed_response")
        self.assertEqual(classify(RuntimeError("APIRuntime.run_turn() returned invalid result facts")),
                         "malformed_response")


class Sanitize(unittest.TestCase):
    def test_secret_keys_and_token_like_text_are_masked(self):
        out = sanitize({"api_key": "abc", "Authorization": "Bearer zzz", "nested": {"bot_token": "1"},
                        "note": "url bot123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234 end", "n": 3})
        self.assertEqual(out["api_key"], "***")
        self.assertEqual(out["Authorization"], "***")
        self.assertEqual(out["nested"]["bot_token"], "***")
        self.assertNotIn("ABCDEFGH", out["note"])
        self.assertEqual(out["n"], 3)

    def test_long_text_is_cut_but_its_length_is_kept(self):
        out = sanitize("x" * 1000)
        self.assertLess(len(out), 260)
        self.assertIn("1000 chars", out)

    def test_objects_and_big_lists_are_made_json_safe(self):
        out = sanitize({"o": object(), "l": list(range(100))})
        self.assertIsInstance(out["o"], str)
        self.assertEqual(len(out["l"]), 20)


class Record(TelemetryCase):
    def test_entry_has_utc_timestamp_method_latency_category_params_and_traceback(self):
        t = make(self.tmp)
        try:
            raise ProviderError("node down")
        except ProviderError as exc:
            entry = t.record("Agent.run", {"prompt": "hi", "api_key": "SECRET"}, 1234.56, "provider_error", exc)
        body = self.text(t)
        self.assertTrue(body.startswith("# SDK_FEEDBACK"))
        self.assertRegex(body, r"## \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z · `Agent.run` · provider_error")
        self.assertIn("- **Latency:** 1234.6 ms", body)
        self.assertIn("ProviderError: node down", body)
        self.assertIn("Traceback (most recent call last)", body)
        self.assertIn('"prompt": "hi"', body)
        self.assertNotIn("SECRET", body)
        self.assertIn("**SDK version:** 9.9.9", body)
        self.assertEqual(entry["category"], "provider_error")

    def test_timestamp_comes_from_the_injected_clock_in_utc(self):
        fixed = datetime(2026, 1, 2, 3, 4, 5, 678000, tzinfo=timezone.utc)
        t = make(self.tmp, clock=lambda: fixed)
        t.record("Agent.run", {}, 1, "timeout")
        self.assertIn("## 2026-01-02T03:04:05.678Z", self.text(t))

    def test_entries_append_and_the_header_is_written_once(self):
        t = make(self.tmp)
        t.record("a", {}, 1, "timeout")
        t.record("b", {}, 2, "provider_error")
        body = self.text(t)
        self.assertEqual(body.count("# SDK_FEEDBACK"), 1)
        self.assertEqual(len(re.findall(r"^## ", body, re.M)), 2)
        self.assertEqual(t.summary(), {"timeout": 1, "provider_error": 1})

    def test_unknown_category_falls_back_to_runtime_error(self):
        entry = make(self.tmp).record("a", {}, 1, "weird")
        self.assertEqual(entry["category"], "runtime_error")

    def test_code_fences_in_content_cannot_break_the_markdown(self):
        t = make(self.tmp)
        t.record("a", {"prompt": "```evil```"}, 1, "timeout", detail="```x```")
        self.assertNotIn("```evil", self.text(t))

    def test_an_unwritable_report_never_raises(self):
        folder = Path(self.tmp) / "dir"
        folder.mkdir()
        t = SDKTelemetry(folder)  # a directory: opening it for append fails
        entry = t.record("a", {}, 1, "timeout")
        self.assertEqual(entry["method"], "a")

    def test_on_record_callback_receives_the_entry_and_its_errors_are_contained(self):
        seen = []
        make(self.tmp, on_record=seen.append).record("a", {}, 1, "timeout")
        self.assertEqual(seen[0]["method"], "a")
        make(self.tmp, on_record=lambda e: 1 / 0).record("a", {}, 1, "timeout")


class Observe(TelemetryCase):
    def test_returns_the_result_and_writes_nothing_when_all_is_fine(self):
        t = make(self.tmp)
        self.assertEqual(t.observe("m", lambda: 42), 42)
        self.assertFalse(t.path.exists())

    def test_exception_is_recorded_with_latency_and_reraised_unchanged(self):
        t = make(self.tmp)
        boom = TurnTimeoutError("too slow")

        def fail():
            raise boom
        with self.assertRaises(TurnTimeoutError) as ctx:
            t.observe("Agent.run", fail, params={"label": "plan"})
        self.assertIs(ctx.exception, boom)
        self.assertIn("· timeout", self.text(t))
        self.assertIn('"label": "plan"', self.text(t))

    def test_keyboard_interrupt_is_not_an_sdk_fault(self):
        t = make(self.tmp)

        def stop():
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            t.observe("m", stop)
        self.assertFalse(t.path.exists())

    def test_validator_problems_become_a_recorded_malformed_response(self):
        t = make(self.tmp)
        with self.assertRaises(MalformedResponse):
            t.observe("Agent.run", lambda: SimpleNamespace(text="", raw={}, run_state="completed"),
                      validate=inspect_agent_result)
        body = self.text(t)
        self.assertIn("malformed_response", body)
        self.assertIn("result.text is empty", body)

    def test_a_crashing_validator_is_reported_not_propagated_raw(self):
        t = make(self.tmp)
        with self.assertRaises(MalformedResponse):
            t.observe("m", lambda: 1, validate=lambda r: 1 / 0)
        self.assertIn("validator crashed", self.text(t))

    def test_slow_successful_calls_are_flagged_but_returned(self):
        t = make(self.tmp, slow_ms=-1)
        self.assertEqual(t.observe("m", lambda: "ok"), "ok")
        self.assertIn("slow_response", self.text(t))


class InspectResult(unittest.TestCase):
    def test_good_result(self):
        self.assertEqual(inspect_agent_result(SimpleNamespace(text="hi", raw={"body": "hi"}, run_state="completed")), [])
        self.assertEqual(inspect_agent_result(SimpleNamespace(text="hi", raw={}, run_state=None)), [])

    def test_bad_results(self):
        self.assertIn("result.text is empty", inspect_agent_result(SimpleNamespace(text="  ", raw={})))
        self.assertTrue(inspect_agent_result(SimpleNamespace(text=None, raw={})))
        self.assertTrue(inspect_agent_result(SimpleNamespace(text="x", raw=[])))
        self.assertTrue(inspect_agent_result(SimpleNamespace(text="x", raw={}, run_state="FAILED")))


class PathRedaction(unittest.TestCase):
    def test_home_and_project_folders_never_reach_the_report(self):
        home, project = str(Path.home()), str(Path(__file__).resolve().parent.parent)
        secret = f"cannot open {home}\\AppData\\x.db and {project.replace(chr(92), '/')}/data/y.db"
        with tempfile.TemporaryDirectory() as tmp:
            telemetry = SDKTelemetry(Path(tmp) / "fb.md", version="9")
            try:
                raise RuntimeError(secret)
            except RuntimeError as err:
                telemetry.record("Agent.run", {"path": f"{home}/z"}, 1, "runtime_error", err, detail=secret)
            body = (Path(tmp) / "fb.md").read_text("utf-8")
        for folder in (home, project):
            for form in (folder, folder.replace(chr(92), "/"), folder.replace(chr(92), chr(92) * 2)):
                self.assertNotIn(form.lower(), body.lower())
        self.assertIn("<home>", body)
        self.assertIn("<project>", body)


if __name__ == "__main__":
    unittest.main()
