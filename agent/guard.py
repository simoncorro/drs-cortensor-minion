"""Nothing is sent unless Guard.check() passes: kill switch, cooldown, quotas and daily budget.

Usage is derived from the ledger, so a restart does not reset any counter. Days and hours are UTC.
"""
import asyncio
import datetime as dt
import hashlib
import json
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from .state import read_json, write_json


@dataclass(frozen=True)
class Task:
    id: str                       # stable across cycles: it is what deduplicates
    target: str                   # endpoint, account, program... used for the per-target cap
    payload: object               # JSON-serializable; with `target` it forms the content fingerprint
    priority: float = 0.0         # higher goes first
    cost: Decimal = Decimal("0")  # in whatever unit the daily budget uses
    expires_at: dt.datetime = None
    retry_safe: bool = False      # True only if sending twice has the effect of sending once


@dataclass(frozen=True)
class Limits:
    per_hour: int = 60
    per_day: int = 500
    per_target_per_day: int = 50
    daily_budget: Decimal = Decimal("100")


class GuardError(ValueError):
    pass


def fingerprint(task):
    content = json.dumps([task.target, task.payload], sort_keys=True)
    return hashlib.sha256(content.encode()).hexdigest()


class Guard:
    def __init__(self, limits, root):
        self.limits = limits
        self.stop_file = Path(root) / "STOP"
        self._cooldown_file = Path(root) / "data" / "cooldown.json"

    def _cooling_until(self):
        until = read_json(self._cooldown_file, {}).get("until")
        return dt.datetime.fromisoformat(until) if until else None

    def cool_down(self, seconds, now):
        """Pause all sends, e.g. after an HTTP 429. Kept on disk."""
        until = now + dt.timedelta(seconds=seconds)
        current = self._cooling_until()
        if not current or until > current:
            write_json(self._cooldown_file, {"until": until.isoformat()})

    def check(self, task, entries, now):
        """entries: ledger rows, excluding this task's own row."""
        if self.stop_file.exists():
            raise GuardError("STOP file present")
        if not task.cost.is_finite() or task.cost < 0:
            raise GuardError(f"invalid cost {task.cost}")
        if task.expires_at and task.expires_at <= now:
            raise GuardError("task expired")
        until = self._cooling_until()
        if until and now < until:
            raise GuardError(f"cooling down until {until.isoformat(timespec='seconds')}")

        now = now.astimezone(dt.timezone.utc)
        today, hour, on_target, spent = 0, 0, 0, Decimal("0")
        for row in entries:
            if row.get("state") == "rejected":
                continue
            stamp = row.get("sentAt") or row.get("queuedAt")
            at = dt.datetime.fromisoformat(stamp).astimezone(dt.timezone.utc) if stamp else None
            if not at or at.date() != now.date():
                continue
            today += 1
            hour += at.hour == now.hour
            on_target += row.get("target") == task.target
            spent += Decimal(row.get("cost", "0"))

        limits = self.limits
        if hour >= limits.per_hour:
            raise GuardError(f"hourly quota of {limits.per_hour} reached")
        if today >= limits.per_day:
            raise GuardError(f"daily quota of {limits.per_day} reached")
        if on_target >= limits.per_target_per_day:
            raise GuardError(f"daily cap of {limits.per_target_per_day} for target {task.target} reached")
        if spent + task.cost > limits.daily_budget:
            raise GuardError(f"daily budget {limits.daily_budget} exceeded: spent {spent}, task costs {task.cost}")


class RateLimiter:
    """Token bucket: `rate` requests per second with bursts of up to `burst`."""

    def __init__(self, rate, burst=1, clock=time.monotonic, sleep=asyncio.sleep):
        if rate <= 0 or burst < 1:
            raise ValueError("rate must be positive and burst at least 1")
        self.rate, self.burst, self._clock, self._sleep = rate, burst, clock, sleep
        self._tokens, self._last = float(burst), clock()
        self._lock = asyncio.Lock()

    async def acquire(self):
        async with self._lock:
            while True:
                now = self._clock()
                self._tokens = min(self.burst, self._tokens + (now - self._last) * self.rate)
                self._last = now
                if self._tokens >= 1 - 1e-9:
                    self._tokens -= 1
                    return
                await self._sleep((1 - self._tokens) / self.rate)
