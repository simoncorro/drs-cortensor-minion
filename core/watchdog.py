"""Run a step with a deadline. Standard library only.

Python cannot kill a thread, so a call that exceeds the timeout is *abandoned*: it keeps running as a
daemon thread (it cannot keep the process alive) while the caller moves on. To stop hung calls from
piling up, no new call starts while `max_abandoned` earlier ones are still alive.
"""
import threading
import time


class CycleTimeout(TimeoutError):
    pass


class ShutdownRequested(Exception):
    """The stop event was set and the running call did not finish within the grace period."""


class Watchdog:
    def __init__(self, max_abandoned=3):
        self.max_abandoned = max_abandoned
        self._abandoned = []

    def abandoned(self):
        self._abandoned = [t for t in self._abandoned if t.is_alive()]
        return len(self._abandoned)

    def run(self, fn, timeout, stop=None, grace=5.0):
        """Return fn(), re-raise its exception, or raise CycleTimeout / ShutdownRequested."""
        if (hung := self.abandoned()) >= self.max_abandoned:
            raise CycleTimeout(f"{hung} earlier calls are still hung; not starting another")
        box, done = {}, threading.Event()

        def work():
            try:
                box["value"] = fn()
            except BaseException as err:  # handed to the caller, never lost in the thread
                box["error"] = err
            finally:
                done.set()

        thread = threading.Thread(target=work, daemon=True, name="watchdog-call")
        thread.start()
        deadline, stop_deadline = time.monotonic() + timeout, None
        while True:
            now = time.monotonic()
            if stop is not None and stop.is_set() and stop_deadline is None:
                stop_deadline = now + grace  # let a nearly-finished call end, but do not wait for a hung one
            limit = deadline if stop_deadline is None else min(deadline, stop_deadline)
            if done.wait(max(0.0, min(0.1, limit - now))):
                break
            if time.monotonic() >= limit:
                self._abandoned.append(thread)
                if stop_deadline is not None and stop_deadline <= deadline:
                    raise ShutdownRequested()
                raise CycleTimeout(f"call exceeded {timeout:g}s and was aborted")
        if "error" in box:
            raise box["error"]
        return box["value"]
