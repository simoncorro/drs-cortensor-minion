import json
import logging
import tempfile
import unittest
from pathlib import Path

from agent.logs import JsonFormatter
from agent.state import single_instance
from agent.watcher import backoff_delay, watch


class BackoffTest(unittest.TestCase):
    def test_grows_exponentially_and_is_capped(self):
        delays = [backoff_delay(n, base=2, cap=30, jitter=lambda: 1.0) for n in range(1, 7)]
        self.assertEqual(delays, [2, 4, 8, 16, 30, 30])

    def test_jitter_stays_in_the_upper_half(self):
        self.assertEqual(backoff_delay(3, base=2, cap=30, jitter=lambda: 0.0), 4)

    def test_a_long_outage_does_not_overflow(self):
        self.assertEqual(backoff_delay(100_000, base=2.0, cap=30, jitter=lambda: 1.0), 30)


class WatchTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.slept = []

    async def run_watch(self, outcomes, once=False):
        async def cycle():
            outcome = outcomes.pop(0)
            if not outcomes:
                (self.root / "STOP").touch()
            if outcome:
                raise outcome

        async def sleep(seconds):
            self.slept.append(seconds)

        with self.assertLogs("agent", "INFO"):
            return await watch(cycle, self.root, interval=60, once=once, sleep=sleep, base=2, jitter=lambda: 1.0)

    async def test_backs_off_on_failures_and_resets_after_a_success(self):
        bad = RuntimeError("boom")
        code = await self.run_watch([bad, bad, None, bad, None])
        self.assertEqual(code, 0)
        # The wait is sliced so STOP is noticed quickly: compare totals per cycle.
        self.assertEqual(sum(self.slept), 2 + 4 + 60 + 2)

    async def test_once_reports_failure(self):
        self.assertEqual(await self.run_watch([RuntimeError("x"), None], once=True), 1)
        self.assertEqual(self.slept, [])

    async def test_stop_file_prevents_any_cycle(self):
        (self.root / "STOP").touch()
        calls = []

        async def cycle():
            calls.append(1)

        with self.assertLogs("agent", "INFO"):
            await watch(cycle, self.root, interval=1)
        self.assertEqual(calls, [])

    async def test_second_instance_exits(self):
        with single_instance(self.root / "data", "watcher"):
            self.assertEqual(await self.run_watch([None], once=True), 2)


class LogTest(unittest.TestCase):
    def test_one_json_object_per_line_with_extra_fields(self):
        record = logging.makeLogRecord({"name": "agent", "levelname": "INFO", "msg": "cycle_done",
                                        "data": {"tasks": 3}})
        line = JsonFormatter().format(record)
        self.assertNotIn("\n", line)
        parsed = json.loads(line)
        self.assertEqual((parsed["event"], parsed["tasks"], parsed["level"]), ("cycle_done", 3, "INFO"))


if __name__ == "__main__":
    unittest.main()
