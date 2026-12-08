import datetime as dt
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from agent.guard import Guard, GuardError, Limits, RateLimiter, Task, fingerprint

NOW = dt.datetime(2030, 1, 2, 12, 30, tzinfo=dt.timezone.utc)


def row(task_id="old", target="t", cost="1", state="done", at="2030-01-02T12:00:00+00:00"):
    return {"task": task_id, "target": target, "cost": cost, "state": state, "queuedAt": at,
            "fingerprint": task_id}


class GuardTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.guard = Guard(Limits(per_hour=2, per_day=3, per_target_per_day=2, daily_budget=Decimal("5")),
                           self.root)
        self.task = Task("new", "t", {"x": 1}, cost=Decimal("1"))

    def check(self, entries, task=None):
        self.guard.check(task or self.task, entries, NOW)

    def refuses(self, text, entries, task=None):
        with self.assertRaisesRegex(GuardError, text):
            self.check(entries, task)

    def test_empty_history_passes(self):
        self.check([])

    def test_hourly_quota(self):
        self.refuses("hourly", [row("a", "u"), row("b", "v")])

    def test_daily_quota(self):
        early = "2030-01-02T01:00:00+00:00"
        self.refuses("daily quota", [row(n, n, at=early) for n in "abc"])

    def test_yesterday_does_not_count(self):
        self.check([row(n, "t", "5", at="2030-01-01T12:00:00+00:00") for n in "abc"])

    def test_per_target_cap(self):
        early = "2030-01-02T01:00:00+00:00"
        self.refuses("target", [row("a", at=early), row("b", at=early)])

    def test_daily_budget(self):
        self.refuses("budget", [row("a", "u", "4.5")])

    def test_budget_is_exact_with_decimals(self):
        guard = Guard(Limits(daily_budget=Decimal("0.3")), self.root)
        guard.check(Task("n", "t", {}, cost=Decimal("0.1")), [row("a", cost="0.1"), row("b", cost="0.1")], NOW)

    def test_pending_counts_and_rejected_does_not(self):
        self.refuses("hourly", [row("a", "u", state="pending"), row("b", "v", state="pending")])
        self.check([row("a", "u", state="rejected"), row("b", "v", state="rejected")])

    def test_expired(self):
        self.refuses("expired", [], Task("n", "t", {}, expires_at=NOW))

    def test_invalid_cost(self):
        for bad in ("-1", "NaN", "Infinity"):
            self.refuses("cost", [], Task("n", "t", {}, cost=Decimal(bad)))

    def test_kill_switch(self):
        (self.root / "STOP").touch()
        self.refuses("STOP", [])

    def test_cooldown_survives_restart(self):
        self.guard.cool_down(60, NOW)
        again = Guard(self.guard.limits, self.root)
        with self.assertRaisesRegex(GuardError, "cooling"):
            again.check(self.task, [], NOW)
        again.check(self.task, [], NOW + dt.timedelta(seconds=61))

    def test_fingerprint_ignores_id_and_key_order(self):
        self.assertEqual(fingerprint(Task("1", "t", {"a": 1, "b": 2})), fingerprint(Task("2", "t", {"b": 2, "a": 1})))
        self.assertNotEqual(fingerprint(Task("1", "t", {"a": 1})), fingerprint(Task("1", "u", {"a": 1})))


class RateLimiterTest(unittest.IsolatedAsyncioTestCase):
    async def test_waits_once_the_burst_is_spent(self):
        clock, slept = [0.0], []

        async def sleep(seconds):
            slept.append(seconds)
            clock[0] += seconds

        limiter = RateLimiter(rate=2, burst=2, clock=lambda: clock[0], sleep=sleep)
        for _ in range(3):
            await limiter.acquire()
        self.assertEqual(slept, [0.5])

    def test_rate_must_be_positive(self):
        with self.assertRaises(ValueError):
            RateLimiter(rate=0)


if __name__ == "__main__":
    unittest.main()
