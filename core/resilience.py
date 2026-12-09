"""Retries with exponential backoff + full jitter, and a circuit breaker with provider failover.

    chain = ProviderChain([("main", call_main), ("backup", call_backup)])
    answer = chain.call(prompt)

Each provider gets up to `failure_threshold` (3) attempts per call, sleeping a random time in
[0, min(cap, base * 2**attempt)] between them. After 3 consecutive failures its circuit opens and the
next provider takes over. After `cooldown` seconds one probe attempt is allowed; success closes the
circuit, failure reopens it. Do not wrap non-idempotent sends (see core.runner.send).
"""
import logging
import random
import time

log = logging.getLogger("resilience")


class AllProvidersFailed(RuntimeError):
    def __init__(self, errors):
        self.errors = errors  # {provider name: last exception}
        super().__init__("; ".join(f"{n}: {type(e).__name__}: {e}" for n, e in errors.items()))


def backoff_delay(attempt, base=1.0, cap=30.0, rng=random):
    """Full jitter: uniform(0, min(cap, base * 2**attempt))."""
    return rng.uniform(0, min(cap, base * 2 ** attempt))


class _Breaker:
    def __init__(self):
        self.failures, self.opened_at = 0, None


class ProviderChain:
    def __init__(self, providers, failure_threshold=3, cooldown=60.0, base=1.0, cap=30.0,
                 retry_on=(Exception,), sleep=time.sleep, clock=time.monotonic, rng=random,
                 on_switch=None, stats=None):
        if not providers:
            raise ValueError("at least one provider is required")
        self.providers = list(providers)
        self.threshold, self.cooldown, self.base, self.cap = failure_threshold, cooldown, base, cap
        self.retry_on, self.sleep, self.clock, self.rng = retry_on, sleep, clock, rng
        self.on_switch, self.stats = on_switch, stats  # stats: anything with inc(key, n=1)
        self._breakers = {name: _Breaker() for name, _ in self.providers}
        self.active = self.providers[0][0]

    def _is_open(self, breaker):
        return breaker.failures >= self.threshold

    def _plan(self):
        """[(name, fn, attempts)]: closed -> full retries, cooled-down open -> one probe, else skipped."""
        now, plan = self.clock(), []
        for name, fn in self.providers:
            b = self._breakers[name]
            if not self._is_open(b):
                plan.append((name, fn, self.threshold))
            elif now - b.opened_at >= self.cooldown:
                plan.append((name, fn, 1))
        if not plan:  # everything is open: probe each once rather than fail without trying
            plan = [(name, fn, 1) for name, fn in self.providers]
        return plan

    def _count(self, failures, index):
        if self.stats and failures:
            self.stats.inc("breaker_recovered", failures)  # errors the retries/failover absorbed
            if index > 0:
                self.stats.inc("breaker_failovers")

    def call(self, *args, **kwargs):
        errors, plan, failures = {}, self._plan(), 0
        for index, (name, fn, attempts) in enumerate(plan):
            breaker = self._breakers[name]
            for attempt in range(attempts):
                try:
                    result = fn(*args, **kwargs)
                except self.retry_on as err:
                    errors[name] = err
                    failures += 1
                    breaker.failures += 1
                    if self._is_open(breaker):
                        breaker.opened_at = self.clock()
                    if attempt + 1 < attempts and not self._is_open(breaker):
                        self.sleep(backoff_delay(attempt, self.base, self.cap, self.rng))
                        continue
                    break
                else:
                    breaker.failures, breaker.opened_at = 0, None
                    self.active = name
                    self._count(failures, index)
                    return result
            log.warning("provider %s failed: %s", name, errors[name])
            if self.on_switch and index + 1 < len(plan):
                self.on_switch(name, plan[index + 1][0])
        raise AllProvidersFailed(errors)
