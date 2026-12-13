"""Stress battery against the openminion SDK: SQLite contention, bad/partial responses, extreme inputs and
abrupt shutdown. Each test that reproduces an SDK defect says so (SDK_FEEDBACK.md #N) and asserts BOTH the
raw SDK behaviour (so the report stays reproducible and a fixed SDK is noticed) and our workaround.

Real-SDK tests are skipped when `openminion` is missing. Tests that need a live Cortensor node are skipped
unless one answers on CORTENSOR_API_URL (default http://127.0.0.1:8080). Failures are simulated with stubs.
"""
import json
import logging
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

from core.resilience import AllProvidersFailed
from src.cortensor_adapter import CortensorAdapter, sanitize_prompt
from src.sdk_telemetry import SDKTelemetry

ROOT = Path(__file__).resolve().parent.parent
DEAD_URL = "http://127.0.0.1:9/api/v2/completions"  # discard port: nothing listens, so no real node is touched
for name in ("resilience", "sdk_telemetry", "cortensor_adapter"):
    logging.getLogger(name).addHandler(logging.NullHandler())
    logging.getLogger(name).propagate = False

try:
    import openminion  # noqa: F401
    HAVE_SDK = True
except ImportError:
    HAVE_SDK = False


def node_alive():
    url = urlparse(os.environ.get("CORTENSOR_API_URL", "http://127.0.0.1:8080"))
    try:
        with socket.create_connection((url.hostname, url.port or 80), timeout=1):
            return True
    except OSError:
        return False


def reply(text="ok"):
    return SimpleNamespace(text=text, raw={"body": text}, run_id="r", thread_id="t", session_id="s",
                           run_state="completed", stats={})


class Script:
    """Stub openminion.Agent: each outcome is a value to return, an exception to raise or a callable."""

    def __init__(self, *outcomes):
        self.outcomes, self.calls = list(outcomes), []

    def run(self, message, **kwargs):
        self.calls.append(message)
        out = self.outcomes[min(len(self.calls), len(self.outcomes)) - 1]
        if callable(out):
            return out()
        if isinstance(out, BaseException):
            raise out
        return out


def make_adapter(tmp, agent, **kw):
    opts = dict(telemetry=SDKTelemetry(Path(tmp) / "fb.md"), agent_factory=lambda cfg, ins: agent, isolate=False,
                sleep=lambda s: None, base=0.0, cap=0.0, timeout=2.0, watchdog_buffer=0.5)
    opts.update(kw)
    return CortensorAdapter(tmp, **opts)


def real_adapter(tmp, timeout=8):
    return CortensorAdapter(tmp, telemetry=SDKTelemetry(Path(tmp) / "fb.md"), timeout=timeout, base_url=DEAD_URL)


# --------------------------------------------------------------------------- 1. SQLite concurrency
@unittest.skipUnless(HAVE_SDK, "openminion not installed")
class SqliteConcurrency(unittest.TestCase):
    def test_parallel_connect_and_write_on_one_database(self):
        """16 threads open the SDK's own connection helper on one fresh file and write: no lock error."""
        from openminion.modules.storage.runtime.sqlite import connect_database
        with tempfile.TemporaryDirectory() as tmp:
            db, errors = Path(tmp) / "race.db", []

            def worker(n):
                try:
                    con = connect_database(db)
                    con.execute("CREATE TABLE IF NOT EXISTS t(a)")
                    for _ in range(20):
                        con.execute("INSERT INTO t VALUES(?)", (n,))
                        con.commit()
                    con.close()
                except Exception as err:  # noqa: BLE001
                    errors.append(f"{type(err).__name__}: {err}")

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
            [t.start() for t in threads]
            [t.join(60) for t in threads]
            self.assertEqual(errors, [])
            check = sqlite3.connect(db)
            self.assertEqual(check.execute("select count(*) from t").fetchone()[0], 16 * 20)
            self.assertEqual(check.execute("pragma integrity_check").fetchone()[0], "ok")
            check.close()

    def test_connect_on_locked_database_leaks_raw_operational_error(self):
        """SDK_FEEDBACK #8: connect_database() on a locked file raises sqlite3.OperationalError, not the
        StorageError it documents, after ~busy_timeout. Workaround: the adapter retries sqlite3.Error."""
        import gc
        from openminion.modules.storage.runtime.sqlite import connect_database
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = Path(tmp) / "held.db"
            holder = sqlite3.connect(db, isolation_level=None)
            holder.execute("PRAGMA journal_mode=DELETE")
            holder.execute("CREATE TABLE t(a)")
            holder.execute("BEGIN EXCLUSIVE")
            try:
                with self.assertRaises(sqlite3.OperationalError) as ctx:
                    connect_database(db)
                self.assertIn("locked", str(ctx.exception))
            finally:
                holder.close()
                gc.collect()  # connect_database leaks its half-configured connection on failure (#8)

    def test_adapter_retries_database_locked(self):
        locked = sqlite3.OperationalError("database is locked")
        with tempfile.TemporaryDirectory() as tmp:
            step = make_adapter(tmp, Script(locked, locked, reply("recovered"))).run("hello")
            self.assertEqual((step.text, step.attempts), ("recovered", 3))

    def test_restart_cycles_reuse_state_without_corruption(self):
        """Open, warm up and close the real SDK runtime 3 times on one state dir (rapid restart)."""
        with tempfile.TemporaryDirectory() as tmp:
            for _ in range(3):
                adapter = real_adapter(tmp, 5)
                try:
                    adapter._warm_up(adapter._get_agent())
                finally:
                    adapter.close()
            dbs = list(Path(tmp).rglob("*.db"))
            self.assertTrue(dbs)
            for db in dbs:
                con = sqlite3.connect(db)
                try:
                    self.assertEqual(con.execute("pragma integrity_check").fetchone()[0], "ok", db.name)
                finally:
                    con.close()

    def test_two_processes_share_one_state_dir(self):
        """Two interpreters warm the SDK on the same state dir at once: both must finish, neither locks."""
        code = ("import sys; sys.path.insert(0, sys.argv[2])\n"
                "from src.cortensor_adapter import CortensorAdapter\n"
                "a = CortensorAdapter(sys.argv[1], base_url=sys.argv[3], timeout=5)\n"
                "a._warm_up(a._get_agent()); a.close(); print('WARM_OK')\n")
        with tempfile.TemporaryDirectory() as tmp:
            procs = [subprocess.Popen([sys.executable, "-c", code, tmp, str(ROOT), DEAD_URL],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT)
                     for _ in range(2)]
            for proc in procs:
                out, err = proc.communicate(timeout=120)
                self.assertIn("WARM_OK", out, err[-800:])
                self.assertNotIn("database is locked", err)


# --------------------------------------------------------------------------- 2. timeouts / bad payloads
class BadResponses(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.addCleanup(self._tmp.cleanup)

    def test_empty_payload_is_retried_then_succeeds(self):
        agent = Script(reply(""), SimpleNamespace(text=None, raw={}, run_state="completed"), reply("fine"))
        step = make_adapter(self.tmp, agent).run("x")
        self.assertEqual((step.text, step.attempts), ("fine", 3))
        self.assertIn("malformed_response", (Path(self.tmp) / "fb.md").read_text("utf-8"))

    def test_failed_run_state_without_exception_is_not_trusted(self):
        bad = SimpleNamespace(text="partial answer", raw={}, run_state="failed")
        with self.assertRaises(AllProvidersFailed):
            make_adapter(self.tmp, Script(bad)).run("x")

    def test_connection_cut_mid_response_every_time_ends_in_all_providers_failed(self):
        agent = Script(ConnectionResetError("peer closed mid-body"))
        with self.assertRaises(AllProvidersFailed):
            make_adapter(self.tmp, agent).run("x")
        self.assertEqual(len(agent.calls), 3)

    def test_truncated_json_body_reaches_the_caller_unretried(self):
        """JSONDecodeError is a ValueError, the class reserved for output validation: not retried."""
        def cut():
            return json.loads('{"text": "par')
        agent = Script(cut, reply("whole"))
        with self.assertRaises(json.JSONDecodeError):
            make_adapter(self.tmp, agent).run("x")
        self.assertEqual(len(agent.calls), 1)

    def test_hung_sdk_is_abandoned_by_the_watchdog(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        agent = Script(lambda: gate.wait(30) and reply("late"))
        adapter = make_adapter(self.tmp, agent, timeout=0.2, watchdog_buffer=0.1, failure_threshold=1)
        started = time.monotonic()
        with self.assertRaises(AllProvidersFailed):
            adapter.run("x")
        self.assertLess(time.monotonic() - started, 5)

    def test_daemon_survives_a_flapping_node(self):
        """ok, fail x3, ok: run() raises only AllProvidersFailed, never crashes, and recovers afterwards."""
        boom = ConnectionRefusedError("refused")
        agent = Script(boom, boom, reply("a"), boom, boom, boom, reply("b"))
        adapter = make_adapter(self.tmp, agent)
        self.assertEqual(adapter.run("1").text, "a")
        with self.assertRaises(AllProvidersFailed):
            adapter.run("2")
        self.assertEqual(adapter.run("3").text, "b")


# --------------------------------------------------------------------------- 3. extreme inputs
class ExtremeInputs(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.addCleanup(self._tmp.cleanup)

    def test_empty_prompts_rejected_before_any_sdk_call(self):
        for bad in ("", "   ", "\n\t", "\x00\x00"):
            agent = Script(reply())
            with self.assertRaises(ValueError, msg=repr(bad)):
                make_adapter(self.tmp, agent).run(bad)
            self.assertEqual(agent.calls, [])

    def test_non_string_prompt_rejected(self):
        for bad in (None, b"bytes", 42):
            with self.assertRaises(ValueError):
                sanitize_prompt(bad)

    def test_lone_surrogate_and_nul_are_cleaned(self):
        self.assertEqual(sanitize_prompt("a\x00b\ud800c"), "ab�c")
        sanitize_prompt("ok \ud83d").encode("utf-8")  # must not raise

    def test_unicode_survives_untouched(self):
        text = "héllo 日本語 🧪 ñandú — ‮RTL‬ \U0001f600 é"
        self.assertEqual(sanitize_prompt(text), text)

    def test_huge_prompt_is_truncated(self):
        self.assertEqual(len(sanitize_prompt("A" * 5_000_000)), 200_000)

    def test_prompt_reaching_sdk_is_clean(self):
        agent = Script(reply("ok"))
        make_adapter(self.tmp, agent).run("x\x00y\udc80z")
        self.assertEqual(agent.calls, ["xy�z"])

    @unittest.skipUnless(HAVE_SDK, "openminion not installed")
    def test_sdk_rejects_lone_surrogate_with_raw_unicode_error(self):
        """SDK_FEEDBACK #9 (raw SDK, no adapter): Agent.run('x\\ud800y') raises UnicodeEncodeError, a ValueError,
        so it is indistinguishable from output validation although the input was at fault. Fails before any
        network use. If a future SDK fixes this the test will fail: delete the finding then."""
        adapter = real_adapter(self.tmp)
        try:
            with self.assertRaises(UnicodeEncodeError) as ctx:
                adapter._get_agent().run("x\ud800y", timeout_seconds=8)
            self.assertIsInstance(ctx.exception, ValueError)
        finally:
            adapter.close()

    @unittest.skipUnless(HAVE_SDK and not node_alive(), "needs the SDK; the dead-port URL makes it node-independent")
    def test_sdk_empty_message_error_is_a_retryable_runtimeerror(self):
        """SDK_FEEDBACK #11: an empty prompt is a deterministic client error but arrives as a RuntimeError
        subclass (TurnRequestError), indistinguishable by type from transient faults."""
        adapter = real_adapter(self.tmp)
        try:
            with self.assertRaises(RuntimeError) as ctx:
                adapter._get_agent().run("", timeout_seconds=8)
            self.assertEqual(type(ctx.exception).__name__, "TurnRequestError")
        finally:
            adapter.close()

    @unittest.skipUnless(HAVE_SDK and node_alive(), "needs a live Cortensor node")
    def test_live_node_roundtrip_with_unicode(self):
        adapter = CortensorAdapter(self.tmp, telemetry=SDKTelemetry(Path(self.tmp) / "fb.md"), timeout=90)
        try:
            self.assertTrue(adapter.run("Reply with the single word OK. Context: ñandú 日本語 🧪").text.strip())
        finally:
            adapter.close()


# --------------------------------------------------------------------------- 4. abrupt shutdown
@unittest.skipUnless(HAVE_SDK, "openminion not installed")
class AbruptShutdown(unittest.TestCase):
    """Run the real agent against a dead port (so it sits in node-recovery, a task 'in progress'), kill it and
    check: it exits promptly, the checkpoint says paused, no SQLite lock survives."""

    def _launch(self, tmp):
        env = dict(os.environ, CORTENSOR_API_URL=DEAD_URL, PYTHONIOENCODING="utf-8")
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        proc = subprocess.Popen([sys.executable, "-m", "src.agent", "stress goal for shutdown", "--timeout", "5",
                                 "--state-dir", str(Path(tmp) / "state"), "--feedback", str(Path(tmp) / "fb.md"),
                                 "--run-id", "shutdown-test"],
                                cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                creationflags=flags)
        checkpoint = Path(tmp) / "state" / "checkpoints" / "shutdown-test.json"
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and proc.poll() is None:
            if checkpoint.exists() and any((Path(tmp) / "state").rglob("*.db")):
                time.sleep(1.5)
                return proc, checkpoint
            time.sleep(0.25)
        proc.kill()
        self.fail(f"agent never reached a checkpoint: {proc.communicate()[1][-800:]}")

    def _assert_no_locks(self, tmp):
        dbs = list((Path(tmp) / "state").rglob("*.db"))
        self.assertTrue(dbs)
        for db in dbs:
            con = sqlite3.connect(db, timeout=2, isolation_level=None)
            try:
                con.execute("BEGIN IMMEDIATE")  # raises 'database is locked' if a writer survived
                con.execute("ROLLBACK")
                self.assertEqual(con.execute("pragma integrity_check").fetchone()[0], "ok", db.name)
            finally:
                con.close()

    @unittest.skipUnless(os.name == "nt", "CTRL_BREAK_EVENT is Windows-only")
    def test_ctrl_break_saves_checkpoint_and_exits_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, checkpoint = self._launch(tmp)
            proc.send_signal(signal.CTRL_BREAK_EVENT)
            try:
                _, err = proc.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                self.fail("agent did not exit within 30 s of Ctrl+Break")
            self.assertEqual(proc.returncode, 130, err[-800:])
            self.assertEqual(json.loads(checkpoint.read_text("utf-8"))["status"], "paused")
            self._assert_no_locks(tmp)

    @unittest.skipIf(os.name == "nt", "SIGTERM cannot be handled on Windows (it is TerminateProcess)")
    def test_sigterm_saves_checkpoint_and_exits_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, checkpoint = self._launch(tmp)
            proc.send_signal(signal.SIGTERM)
            _, err = proc.communicate(timeout=30)
            self.assertEqual(proc.returncode, 130, err[-800:])
            self.assertEqual(json.loads(checkpoint.read_text("utf-8"))["status"], "paused")
            self._assert_no_locks(tmp)

    def test_hard_kill_leaves_no_lock_and_checkpoint_is_resumable(self):
        """TerminateProcess / SIGKILL: no handler can run. The WAL databases must still open and the
        checkpoint must still be loadable so the next start resumes."""
        with tempfile.TemporaryDirectory() as tmp:
            proc, checkpoint = self._launch(tmp)
            proc.kill()
            proc.communicate(timeout=30)
            self.assertNotIn(json.loads(checkpoint.read_text("utf-8"))["status"], ("done", "failed"))
            self._assert_no_locks(tmp)

    def test_install_shutdown_signals_maps_signal_to_keyboardinterrupt(self):
        from src.agent import install_shutdown_signals
        signum = getattr(signal, "SIGBREAK", signal.SIGTERM)
        before = signal.getsignal(signum)
        undo = install_shutdown_signals()
        try:
            self.assertIsNot(signal.getsignal(signum), before)
            with self.assertRaises(KeyboardInterrupt):
                signal.getsignal(signum)(signum, None)
        finally:
            undo()
        self.assertIs(signal.getsignal(signum), before)


if __name__ == "__main__":
    unittest.main()
