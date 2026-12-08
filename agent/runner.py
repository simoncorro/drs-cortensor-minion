"""Prioritize, deduplicate and execute tasks with an idempotency key that is on disk before the request leaves.

An executor is `async def execute(task, idempotency_key) -> Result`. An exception means "outcome unknown".
"""
import datetime as dt
import uuid
from dataclasses import dataclass

from .guard import GuardError, fingerprint
from .state import AlreadyRunning, single_instance

DEFAULT_COOLDOWN = 60


@dataclass(frozen=True)
class Result:
    status: str               # done | rejected | rate_limited | not_sent | unknown
    detail: str = ""
    retry_after: float = None


def result_from_reply(reply):
    """Map an HTTP reply of a write request to a Result. Anything doubtful stays 'unknown'."""
    if 200 <= reply.status < 300:
        return Result("done", f"HTTP {reply.status}")
    if reply.status == 429:
        return Result("rate_limited", "HTTP 429", reply.retry_after)
    if 400 <= reply.status < 500 and reply.status not in (408, 409, 425):
        return Result("rejected", f"HTTP {reply.status}")
    return Result("unknown", f"HTTP {reply.status}")


def prioritize(tasks):
    """Highest priority first, then nearest deadline; ties keep their arrival order."""
    last = dt.datetime.max.replace(tzinfo=dt.timezone.utc)
    return sorted(tasks, key=lambda t: (-t.priority, t.expires_at or last))


async def run_batch(tasks, execute, ledger, guard, now=None, dry_run=False, max_attempts=3):
    """Only one process at a time may send from a ledger. A dry run writes nothing."""
    now = now or dt.datetime.now(dt.timezone.utc)
    if dry_run:
        return await _run(tasks, execute, ledger, list(ledger.entries), guard, now, True, max_attempts)
    try:
        with single_instance(ledger.path.parent, "submit"):
            ledger.reload()  # another process may have sent since it was read
            return await _run(tasks, execute, ledger, ledger.entries, guard, now, False, max_attempts)
    except AlreadyRunning:
        return [{"task": t.id, "skipped": "another submission is in progress"} for t in tasks]


async def _run(tasks, execute, ledger, entries, guard, now, dry_run, max_attempts):
    results, seen = [], set()
    for task in prioritize(tasks):
        if task.id in seen:
            continue
        seen.add(task.id)
        out = {"task": task.id}
        results.append(out)
        row = next((r for r in entries if r["task"] == task.id), None)
        try:
            mark = fingerprint(task)
            if row and row["state"] != "pending":
                raise GuardError(f"already {row['state']}")
            if row and row["fingerprint"] != mark:
                raise GuardError("content changed while a send is unconfirmed")
            if row and not task.retry_safe:
                raise GuardError("unconfirmed send: reconcile by hand (--resolve)")
            if row and row["attempts"] >= max_attempts:
                raise GuardError(f"{max_attempts} attempts without confirmation: reconcile by hand (--resolve)")
            others = [r for r in entries if r is not row]
            if any(r.get("fingerprint") == mark for r in others):
                raise GuardError("identical content already sent")
            guard.check(task, others, now)
        except (GuardError, TypeError) as err:  # TypeError: payload is not JSON-serializable
            out["skipped"] = str(err)
            continue

        if not row:
            row = {"task": task.id, "target": task.target, "cost": str(task.cost), "state": "pending",
                   "fingerprint": mark, "attempts": 0, "queuedAt": now.isoformat(timespec="seconds"),
                   "idempotencyKey": str(uuid.uuid4())}
            entries.append(row)
        if dry_run:
            out["ready"] = True
            continue

        row["attempts"] += 1
        ledger.save()  # key is on disk before the request leaves
        try:
            result = await execute(task, row["idempotencyKey"])
            status, detail = result.status, result.detail
        except Exception as err:  # unknown outcome: keep the row
            result, status, detail = None, "unknown", f"{type(err).__name__}: {err}"

        out.update(status=status, detail=detail)
        # Only a first attempt can prove nothing happened: after an unknown one, the row must stay.
        first = row["attempts"] == 1
        if status == "done":
            row.update(state="done", sentAt=now.isoformat(timespec="seconds"))
        elif status == "rejected" and first:
            row["state"] = "rejected"
        elif status in ("rate_limited", "not_sent") and first:
            entries.remove(row)
        else:
            out["error"] = f"unconfirmed send: {detail or status}"
        if status == "rate_limited":
            guard.cool_down(result.retry_after or DEFAULT_COOLDOWN, now)
        ledger.save()
    return results
