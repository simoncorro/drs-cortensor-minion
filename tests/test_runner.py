import datetime as dt
import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from agent.guard import Guard, Limits, Task
from agent.client import Reply
from agent.runner import Result, prioritize, result_from_reply, run_batch
from agent.state import Ledger, single_instance

NOW = dt.datetime(2030, 1, 2, 12, 0, tzinfo=dt.timezone.utc)


class Executor:
    """Replays the scripted outcomes, recording each call and what was on disk at that moment."""

    def __init__(self, ledger_path, *outcomes):
        self.path, self.outcomes, self.calls, self.on_disk = ledger_path, list(outcomes), [], []

    async def __call__(self, task, key):
        self.calls.append((task.id, key))
        self.on_disk.append(json.loads(self.path.read_text("utf-8")))
        outcome = self.outcomes.pop(0) if self.outcomes else Result("done")
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class RunnerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "data" / "ledger.json"
        self.guard = Guard(Limits(per_hour=10), self.root)

    async def run_tasks(self, executor, *tasks, **kwargs):
        return await run_batch(list(tasks), executor, Ledger(self.path), self.guard, now=NOW, **kwargs)

    def executor(self, *outcomes):
        return Executor(self.path, *outcomes)

    def rows(self):
        return Ledger(self.path).entries

    def test_priority_then_deadline_then_arrival(self):
        soon = NOW + dt.timedelta(hours=1)
        tasks = [Task("a", "t", 1), Task("b", "t", 2, priority=5), Task("c", "t", 3, expires_at=soon),
                 Task("d", "t", 4)]
        self.assertEqual([t.id for t in prioritize(tasks)], ["b", "c", "a", "d"])

    async def test_key_is_on_disk_before_the_request_leaves(self):
        executor = self.executor()
        await self.run_tasks(executor, Task("a", "t", 1))
        saved = executor.on_disk[0][0]
        self.assertEqual((saved["state"], saved["idempotencyKey"]), ("pending", executor.calls[0][1]))
        self.assertEqual(self.rows()[0]["state"], "done")

    async def test_done_task_and_identical_content_are_not_resent(self):
        executor = self.executor()
        await self.run_tasks(executor, Task("a", "t", 1))
        out = await self.run_tasks(executor, Task("a", "t", 1), Task("b", "t", 1))
        self.assertEqual(len(executor.calls), 1)
        self.assertEqual(out[0]["skipped"], "already done")
        self.assertIn("identical", out[1]["skipped"])

    async def test_duplicates_inside_one_batch(self):
        executor = self.executor()
        await self.run_tasks(executor, Task("a", "t", 1), Task("a", "t", 2), Task("b", "t", 1))
        self.assertEqual(len(executor.calls), 1)

    async def test_retry_safe_task_reuses_its_key(self):
        executor = self.executor(OSError("dropped"))
        task = Task("a", "t", 1, retry_safe=True)
        first = await self.run_tasks(executor, task)
        self.assertIn("unconfirmed", first[0]["error"])
        await self.run_tasks(executor, task)
        self.assertEqual(executor.calls[0], executor.calls[1])
        self.assertEqual(self.rows()[0]["state"], "done")

    async def test_unsafe_task_is_never_resent_after_an_unknown_outcome(self):
        executor = self.executor(Result("unknown"))
        await self.run_tasks(executor, Task("a", "t", 1))
        out = await self.run_tasks(executor, Task("a", "t", 1))
        self.assertEqual(len(executor.calls), 1)
        self.assertIn("reconcile", out[0]["skipped"])

    async def test_changed_content_while_unconfirmed_is_refused(self):
        executor = self.executor(Result("unknown"))
        await self.run_tasks(executor, Task("a", "t", 1, retry_safe=True))
        out = await self.run_tasks(executor, Task("a", "t", 2, retry_safe=True))
        self.assertEqual(len(executor.calls), 1)
        self.assertIn("changed", out[0]["skipped"])

    async def test_attempts_are_capped(self):
        executor = self.executor(*[Result("unknown")] * 5)
        for _ in range(5):
            await self.run_tasks(executor, Task("a", "t", 1, retry_safe=True), max_attempts=3)
        self.assertEqual(len(executor.calls), 3)

    async def test_rejected_is_remembered_and_costs_nothing(self):
        self.guard = Guard(Limits(daily_budget=Decimal("1")), self.root)
        executor = self.executor(Result("rejected"))
        await self.run_tasks(executor, Task("a", "t", 1, cost=Decimal("1")))
        await self.run_tasks(executor, Task("a", "t", 1, cost=Decimal("1")),
                             Task("b", "t", 2, cost=Decimal("1")))
        self.assertEqual([c[0] for c in executor.calls], ["a", "b"])

    async def test_not_sent_is_forgotten(self):
        executor = self.executor(Result("not_sent"))
        await self.run_tasks(executor, Task("a", "t", 1))
        self.assertEqual(self.rows(), [])

    async def test_rate_limit_stops_the_batch_and_cools_down(self):
        executor = self.executor(Result("rate_limited", retry_after=120))
        out = await self.run_tasks(executor, Task("a", "t", 1), Task("b", "t", 2))
        self.assertEqual(len(executor.calls), 1)
        self.assertIn("cooling", out[1]["skipped"])
        self.assertEqual(self.rows(), [])

    async def test_a_later_refusal_does_not_erase_an_unconfirmed_send(self):
        for status in ("rejected", "rate_limited", "not_sent"):
            self.path.unlink(missing_ok=True)
            self.guard = Guard(Limits(), self.root / status)
            executor = self.executor(Result("unknown"), Result(status))
            await self.run_tasks(executor, Task("a", "t", 1, retry_safe=True))
            await self.run_tasks(executor, Task("a", "t", 1, retry_safe=True))
            self.assertEqual([r["state"] for r in self.rows()], ["pending"], status)

    def test_http_statuses(self):
        expected = {200: "done", 202: "done", 400: "rejected", 409: "unknown", 408: "unknown",
                    429: "rate_limited", 500: "unknown", 302: "unknown"}
        for code, status in expected.items():
            self.assertEqual(result_from_reply(Reply(code, {}, b"", "h")).status, status, code)

    async def test_dry_run_sends_and_writes_nothing_but_applies_quotas(self):
        self.guard = Guard(Limits(per_hour=1), self.root)
        executor = self.executor()
        out = await self.run_tasks(executor, Task("a", "t", 1), Task("b", "t", 2), dry_run=True)
        self.assertEqual((executor.calls, self.path.exists()), ([], False))
        self.assertTrue(out[0]["ready"])
        self.assertIn("hourly", out[1]["skipped"])

    async def test_second_process_cannot_send(self):
        executor = self.executor()
        with single_instance(self.path.parent, "submit"):
            out = await self.run_tasks(executor, Task("a", "t", 1))
        self.assertEqual(executor.calls, [])
        self.assertIn("in progress", out[0]["skipped"])

    async def test_stale_ledger_object_is_reloaded(self):
        executor = self.executor()
        stale = Ledger(self.path)
        await self.run_tasks(executor, Task("a", "t", 1))
        await run_batch([Task("a", "t", 1)], executor, stale, self.guard, now=NOW)
        self.assertEqual(len(executor.calls), 1)

    async def test_corrupt_ledger_stops_the_run(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{}", "utf-8")
        with self.assertRaises(ValueError):
            Ledger(self.path)

    async def test_resolve_by_hand(self):
        executor = self.executor(Result("unknown"), Result("unknown"))
        await self.run_tasks(executor, Task("a", "t", 1), Task("b", "t", 2))
        ledger = Ledger(self.path)
        ledger.resolve("a", "done")
        ledger.resolve("b", "forget")
        self.assertEqual([(r["task"], r["state"]) for r in self.rows()], [("a", "done")])
        with self.assertRaises(KeyError):
            ledger.resolve("zz", "done")


if __name__ == "__main__":
    unittest.main()
