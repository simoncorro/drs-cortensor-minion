import logging
import random
import unittest

from core.resilience import AllProvidersFailed, ProviderChain, backoff_delay


logging.getLogger("resilience").addHandler(logging.NullHandler())  # keep test output quiet
logging.getLogger("resilience").propagate = False


class Boom(Exception):
    pass


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def provider(*outcomes):
    """Callable replaying outcomes: an Exception is raised, anything else returned. Counts calls."""
    calls = []

    def run(*args, **kw):
        calls.append(args)
        out = outcomes[min(len(calls), len(outcomes)) - 1]
        if isinstance(out, Exception):
            raise out
        return out
    run.calls = calls
    return run


def chain(*providers, **kw):
    kw.setdefault("sleep", lambda s: None)
    kw.setdefault("clock", Clock())
    return ProviderChain([(f"p{i}", p) for i, p in enumerate(providers)], **kw)


class Backoff(unittest.TestCase):
    def test_full_jitter_stays_within_exponential_ceiling(self):
        rng = random.Random(1)
        for attempt in range(6):
            for _ in range(50):
                d = backoff_delay(attempt, base=1, cap=30, rng=rng)
                self.assertTrue(0 <= d <= min(30, 2 ** attempt))

    def test_ceiling_grows_and_is_capped(self):
        top = type("Top", (), {"uniform": staticmethod(lambda a, b: b)})
        self.assertEqual([backoff_delay(n, 1, 10, top) for n in range(5)], [1, 2, 4, 8, 10])

    def test_jitter_actually_varies(self):
        rng = random.Random(7)
        self.assertGreater(len({backoff_delay(4, 1, 30, rng) for _ in range(20)}), 5)


class Retry(unittest.TestCase):
    def test_retries_transient_failures_then_succeeds_on_same_provider(self):
        primary = provider(Boom(), Boom(), "ok")
        backup = provider("backup")
        self.assertEqual(chain(primary, backup).call("q"), "ok")
        self.assertEqual(len(primary.calls), 3)
        self.assertEqual(backup.calls, [])

    def test_sleeps_between_attempts_with_backoff(self):
        slept = []
        c = chain(provider(Boom(), Boom(), "ok"), sleep=slept.append, rng=random.Random(0))
        c.call()
        self.assertEqual(len(slept), 2)
        self.assertTrue(all(s >= 0 for s in slept))

    def test_non_retryable_error_propagates_immediately(self):
        primary = provider(ValueError("bad request"))
        c = chain(primary, provider("b"), retry_on=(Boom,))
        with self.assertRaises(ValueError):
            c.call()
        self.assertEqual(len(primary.calls), 1)


class CircuitBreaker(unittest.TestCase):
    def test_three_consecutive_failures_switch_to_backup(self):
        primary, backup = provider(Boom()), provider("from-backup")
        c = chain(primary, backup)
        self.assertEqual(c.call("q"), "from-backup")
        self.assertEqual(len(primary.calls), 3)
        self.assertEqual(c.active, "p1")

    def test_open_circuit_skips_primary_on_later_calls(self):
        primary, backup = provider(Boom()), provider("b")
        c = chain(primary, backup)
        c.call()
        c.call()
        self.assertEqual(len(primary.calls), 3)  # not touched again
        self.assertEqual(len(backup.calls), 2)

    def test_half_open_after_cooldown_and_recovery_returns_to_primary(self):
        clock = Clock()
        primary, backup = provider(Boom(), Boom(), Boom(), "recovered"), provider("b")
        c = chain(primary, backup, clock=clock, cooldown=60)
        c.call()
        clock.now = 61
        self.assertEqual(c.call(), "recovered")
        self.assertEqual(c.active, "p0")

    def test_failed_probe_reopens_immediately_with_a_single_attempt(self):
        clock = Clock()
        primary, backup = provider(Boom()), provider("b")
        c = chain(primary, backup, clock=clock, cooldown=60)
        c.call()
        clock.now = 61
        self.assertEqual(c.call(), "b")
        self.assertEqual(len(primary.calls), 4)  # 3 + one probe only

    def test_success_resets_the_failure_count(self):
        primary = provider(Boom(), Boom(), "ok", Boom(), Boom(), "ok")
        c = chain(primary, provider("b"))
        c.call()
        c.call()
        self.assertEqual(c.active, "p0")

    def test_all_providers_failing_raises_with_every_cause(self):
        c = chain(provider(Boom("a")), provider(Boom("b")))
        with self.assertRaises(AllProvidersFailed) as ctx:
            c.call()
        self.assertEqual(sorted(ctx.exception.errors), ["p0", "p1"])

    def test_when_every_circuit_is_open_it_still_tries_instead_of_failing_blind(self):
        c = chain(provider(Boom(), Boom(), Boom(), "late"), provider(Boom()))
        with self.assertRaises(AllProvidersFailed):
            c.call()
        self.assertEqual(c.call(), "late")

    def test_state_change_is_reported_to_the_callback(self):
        events = []
        c = chain(provider(Boom()), provider("b"), on_switch=lambda a, b: events.append((a, b)))
        c.call()
        self.assertEqual(events, [("p0", "p1")])




class Recorder:
    def __init__(self):
        self.counts = {}

    def inc(self, key, n=1):
        self.counts[key] = self.counts.get(key, 0) + n


class BreakerStats(unittest.TestCase):
    def test_errors_absorbed_by_retries_are_counted_as_recovered(self):
        rec = Recorder()
        chain(provider(Boom(), Boom(), "ok"), provider("b"), stats=rec).call()
        self.assertEqual(rec.counts, {"breaker_recovered": 2})

    def test_a_failover_counts_its_failures_and_the_switch(self):
        rec = Recorder()
        chain(provider(Boom()), provider("b"), stats=rec).call()
        self.assertEqual(rec.counts, {"breaker_recovered": 3, "breaker_failovers": 1})

    def test_a_clean_call_and_a_total_failure_count_nothing(self):
        rec = Recorder()
        chain(provider("ok"), stats=rec).call()
        with self.assertRaises(AllProvidersFailed):
            chain(provider(Boom()), provider(Boom()), stats=rec).call()
        self.assertEqual(rec.counts, {})


if __name__ == "__main__":
    unittest.main()
