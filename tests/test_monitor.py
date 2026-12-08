import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

from agent.guard import Guard, Limits
from agent.monitor import Monitor, MonitorError, normalize
from agent.runner import Result, run_batch
from agent.state import Ledger
from agent.watcher import watch

URL = "https://site.example/status?token=SECRET"
NOW = dt.datetime(2030, 1, 2, 12, 0, tzinfo=dt.timezone.utc)


class NormalizeTest(unittest.TestCase):
    def test_json_ignores_key_order_and_chosen_keys(self):
        one = normalize(b'{"a": 1, "b": [{"ts": 1, "v": 2}]}', "application/json", {"ts"})
        two = normalize(b'{"b": [{"v": 2, "ts": 9}], "a": 1}', "application/json", {"ts"})
        self.assertEqual(one, two)

    def test_html_keeps_visible_text_only(self):
        page = (b"<!doctype html><html><head><title>x</title></head><body><nav>menu</nav>"
                b"<script>var nonce=1</script><p>Price:   <b>10</b></p><br><div>Open</div></body></html>")
        self.assertEqual(normalize(page, "text/html"), "Price: 10\nOpen")

    def test_plain_text_and_unknown_charset(self):
        self.assertEqual(normalize(b"a  b\n\n c ", "text/plain; charset=nope"), "a b\nc")

    def test_invalid_json_is_compared_as_text(self):
        self.assertEqual(normalize(b"{oops", "application/json"), "{oops")


class Site:
    """Transport whose reply per URL the test can change."""

    def __init__(self):
        self.replies, self.calls = {}, []

    def set(self, url, body, status=200, headers=None):
        self.replies[url] = (status, headers or {"Content-Type": "text/plain"}, body.encode())

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append(url)
        return self.replies[url]


class MonitorTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.site = Site()
        self.site.set(URL, "one")
        self.now = NOW

    def monitor(self, *urls):
        async def sleep(seconds):
            pass

        return Monitor(urls or [URL], self.root, transport=self.site, sleep=sleep, clock=lambda: self.now)

    async def test_first_sight_is_a_baseline(self):
        self.assertEqual(await self.monitor().poll(), [])

    async def test_change_is_offered_again_after_a_restart(self):
        await self.monitor().poll()
        self.site.set(URL, "two")
        first = await self.monitor().poll()
        self.now += dt.timedelta(minutes=5)
        again = await self.monitor().poll()
        self.assertEqual(first, again)
        self.assertEqual(first[0].payload["version"], 1)

    async def test_going_back_to_old_content_is_a_new_task(self):
        monitor, seen = self.monitor(), []
        await monitor.poll()
        for body in ("two", "one", "two"):
            self.now += dt.timedelta(minutes=1)
            self.site.set(URL, body)
            seen += await monitor.poll()
        self.assertEqual(len({t.id for t in seen}), 3)

    async def test_query_string_stays_out_of_task_and_state(self):
        monitor = self.monitor()
        await monitor.poll()
        self.site.set(URL, "two")
        task = (await monitor.poll())[0]
        self.assertNotIn("SECRET", repr(task))
        self.assertNotIn("SECRET", (self.root / "data" / "monitor_state.json").read_text("utf-8"))

    async def test_one_bad_url_does_not_hide_the_others(self):
        other = "https://other.example/x"
        self.site.set(other, "", 500)
        with self.assertLogs("agent", "WARNING"):
            await self.monitor(other, URL).poll()
        self.assertIn(URL, self.site.calls)

    async def test_all_urls_failing_raises_so_the_loop_backs_off(self):
        self.site.set(URL, "", 500)
        with self.assertLogs("agent", "WARNING"), self.assertRaises(MonitorError):
            await self.monitor().poll()

    async def test_empty_page_does_not_replace_the_baseline(self):
        monitor = self.monitor()
        await monitor.poll()
        self.site.set(URL, "   ")
        with self.assertLogs("agent", "WARNING"), self.assertRaises(MonitorError):
            await monitor.poll()
        self.site.set(URL, "one")
        self.assertEqual(await monitor.poll(), [])

    async def test_a_refusal_stops_further_requests(self):
        self.site.set(URL, "", 403)
        monitor = self.monitor()
        with self.assertLogs("agent", "WARNING"):
            await monitor.poll()
        await monitor.poll()
        self.assertEqual(len(self.site.calls), 1)

    async def test_long_retry_after_is_respected(self):
        self.site.set(URL, "", 429, {"Retry-After": "600"})
        monitor = self.monitor()
        with self.assertLogs("agent", "WARNING"), self.assertRaises(MonitorError):
            await monitor.poll()
        await monitor.poll()
        self.assertEqual(len(self.site.calls), 1)
        self.now += dt.timedelta(seconds=601)
        self.site.set(URL, "one")
        await monitor.poll()
        self.assertEqual(len(self.site.calls), 2)

    async def test_inside_the_watch_loop_each_change_runs_once(self):
        monitor, done = self.monitor(), []
        bodies = ["one", "two", "two", "three", "three"]
        ledger = self.root / "data" / "ledger.json"

        async def execute(task, key):
            done.append(task.payload["version"])
            return Result("done")

        async def cycle():
            self.site.set(URL, bodies.pop(0))
            self.now += dt.timedelta(minutes=1)
            await run_batch(await monitor.poll(), execute, Ledger(ledger), Guard(Limits(), self.root), now=self.now)
            if not bodies:
                (self.root / "STOP").touch()

        async def sleep(seconds):
            pass

        with self.assertLogs("agent", "INFO"):
            await watch(cycle, self.root, interval=1, sleep=sleep)
        self.assertEqual(done, [1, 2])
        self.assertEqual(len(json.loads(ledger.read_text("utf-8"))), 2)


if __name__ == "__main__":
    unittest.main()
