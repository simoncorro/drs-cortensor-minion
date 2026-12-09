import dataclasses
import json
import logging
import os
import signal
import threading
import time
import unittest
from unittest import mock

from config.settings import ConfigError, load_settings
from core import monitoring, source_monitor
from core.guard import History
from core.source_monitor import PidLock, load_json, save_json
from core.stats import Stats, totals
from core.watchdog import CycleTimeout, ShutdownRequested, Watchdog
from scripts import healthcheck
from tests.test_guard import ENV, NOW, Base


def hang(test):
    """A function that blocks until released; released automatically when the test ends."""
    release = threading.Event()
    test.addCleanup(release.set)
    return lambda: release.wait(30), release


class WatchdogTests(unittest.TestCase):
    def test_returns_the_result_and_propagates_errors(self):
        self.assertEqual(Watchdog().run(lambda: 42, 5), 42)
        with self.assertRaises(KeyError):
            Watchdog().run(lambda: {}["x"], 5)

    def test_a_hung_call_is_aborted_after_the_timeout(self):
        fn, _ = hang(self)
        started = time.monotonic()
        with self.assertRaisesRegex(CycleTimeout, "0.2"):
            Watchdog().run(fn, 0.2)
        self.assertLess(time.monotonic() - started, 3)

    def test_it_keeps_working_after_a_timeout(self):
        fn, _ = hang(self)
        dog = Watchdog()
        with self.assertRaises(CycleTimeout):
            dog.run(fn, 0.1)
        self.assertEqual(dog.run(lambda: "next", 5), "next")

    def test_abandoned_threads_are_capped_instead_of_piling_up(self):
        fn, release = hang(self)
        dog, ran = Watchdog(max_abandoned=2), []
        for _ in range(2):
            with self.assertRaises(CycleTimeout):
                dog.run(fn, 0.1)
        with self.assertRaisesRegex(CycleTimeout, "still hung"):
            dog.run(lambda: ran.append(1), 5)
        self.assertEqual(ran, [])
        release.set()
        time.sleep(0.2)
        self.assertEqual(dog.run(lambda: "ok", 5), "ok")

    def test_shutdown_request_abandons_a_hung_call_after_the_grace_period(self):
        fn, _ = hang(self)
        stop = threading.Event()
        threading.Timer(0.1, stop.set).start()
        started = time.monotonic()
        with self.assertRaises(ShutdownRequested):
            Watchdog().run(fn, 30, stop=stop, grace=0.2)
        self.assertLess(time.monotonic() - started, 3)

    def test_shutdown_request_lets_a_quick_call_finish(self):
        stop = threading.Event()
        stop.set()
        self.assertEqual(Watchdog().run(lambda: (time.sleep(0.05), "done")[1], 5, stop=stop, grace=2), "done")


class StatsTests(Base):
    def test_counters_survive_restarts_and_are_summed_across_processes(self):
        path = self.root / "data" / "stats" / "watcher.json"
        first = Stats(path)
        first.inc("cycles_ok", 2)
        second = Stats(path)  # the daemon restarted
        second.inc("cycles_ok")
        Stats(self.root / "data" / "stats" / "runner.json").inc("breaker_recovered", 4)
        total = totals(self.root / "data" / "stats")
        self.assertEqual((total["cycles_ok"], total["breaker_recovered"]), (3, 4))
        self.assertEqual(Stats(path).restarts, 3)

    def test_a_corrupt_stats_file_does_not_stop_the_daemon(self):
        path = self.root / "data" / "stats" / "watcher.json"
        Stats(path).inc("cycles_ok")
        path.write_text("{trunc", "utf-8")
        Stats(path).inc("cycles_ok")  # no exception; at most the last increment is lost
        self.assertGreaterEqual(totals(path.parent)["cycles_ok"], 1)


class LoopBase(Base):
    def setUp(self):
        super().setUp()
        self.fast = dataclasses.replace(self.settings, poll_seconds=0.01, cycle_timeout_seconds=1.0,
                                        telegram_bot_token="123:secret", telegram_chat_id="42")
        self.alerts, self.stop = [], threading.Event()

    def notify(self, settings, text):
        self.alerts.append(text)

    def loop(self, cycle, settings=None, **kw):
        kw.setdefault("notify", self.notify)
        kw.setdefault("stop", self.stop)
        kw.setdefault("install_signals", False)
        return source_monitor.run_loop("watcher", cycle, settings or self.fast, **kw)

    def data(self, name):
        return load_json(self.root / "data" / name, None)


class WatchdogInTheLoop(LoopBase):
    def test_a_hung_cycle_is_aborted_logged_alerted_and_the_next_cycle_runs(self):
        fn, _ = hang(self)
        calls, beats = [], []

        def cycle():
            calls.append(1)
            if len(calls) == 1:
                fn()
                return []
            beats.append(self.data("watcher.heartbeat.json"))
            self.stop.set()
            return ["fine"]

        with self.assertLogs("watcher", logging.ERROR) as logs:
            self.assertEqual(self.loop(cycle), 0)
        self.assertEqual(len(calls), 2)
        self.assertIn("CycleTimeout", logs.output[0])
        self.assertIn("CycleTimeout", beats[0]["error"])
        self.assertTrue(beats[0]["alerted"])
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("watcher", self.alerts[0])
        self.assertLess(len(self.alerts[0]), 200)
        total = totals(self.root / "data" / "stats")
        self.assertEqual((total["cycles_timeout"], total["cycles_ok"]), (1, 1))
        self.assertIsNone(self.data("watcher.heartbeat.json")["error"])

    def test_a_storm_of_timeouts_alerts_once_until_the_cooldown_passes(self):
        fn, _ = hang(self)
        calls, now = [], [1000.0]

        def cycle():
            calls.append(1)
            if len(calls) == 3:
                self.stop.set()
                return []
            fn()

        with self.assertLogs("watcher", logging.ERROR):
            self.loop(cycle, clock=lambda: now[0])
        self.assertEqual(len(self.alerts), 1)

    def test_a_new_alert_is_sent_after_the_cooldown(self):
        fn, _ = hang(self)
        calls, now = [], [1000.0]

        def cycle():
            calls.append(1)
            if len(calls) == 3:
                self.stop.set()
                return []
            now[0] += 5000
            fn()

        with self.assertLogs("watcher", logging.ERROR):
            self.loop(cycle, clock=lambda: now[0])
        self.assertEqual(len(self.alerts), 2)

    def test_no_telegram_configured_still_aborts_and_continues(self):
        fn, _ = hang(self)
        calls = []

        def cycle():
            calls.append(1)
            if len(calls) == 2:
                self.stop.set()
                return []
            fn()

        quiet = dataclasses.replace(self.fast, telegram_bot_token="", telegram_chat_id="")
        with self.assertLogs("watcher", logging.ERROR):
            self.loop(cycle, quiet)
        self.assertEqual((len(calls), self.alerts), (2, []))

    def test_a_failing_alert_never_stops_the_loop_nor_leaks_the_token(self):
        fn, _ = hang(self)
        calls = []

        def cycle():
            calls.append(1)
            if len(calls) == 2:
                self.stop.set()
                return []
            fn()

        def broken(settings, text):
            raise OSError("https://api.telegram.org/bot123:secret/sendMessage")

        with self.assertLogs("watcher", logging.WARNING) as logs:
            self.loop(cycle, notify=broken)
        self.assertEqual(len(calls), 2)
        self.assertNotIn("secret", "\n".join(logs.output))

    def test_a_cycle_that_raises_is_not_a_timeout(self):
        calls = []

        def cycle():
            calls.append(1)
            if len(calls) == 2:
                self.stop.set()
                return []
            raise ValueError("bad data")

        with self.assertLogs("watcher", logging.ERROR):
            self.loop(cycle)
        total = totals(self.root / "data" / "stats")
        self.assertEqual((total["cycles_failed"], total.get("cycles_timeout", 0)), (1, 0))
        self.assertEqual(self.alerts, [])  # plain errors are the healthcheck's job

    def test_once_mode_reports_a_hung_cycle_as_failure(self):
        fn, _ = hang(self)
        with self.assertLogs("watcher", logging.ERROR):
            self.assertEqual(self.loop(fn, once=True), 1)


class Signals(LoopBase):
    def run_with_signal(self, signum, cycle):
        before = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
        code = source_monitor.run_loop("watcher", cycle, self.fast, notify=self.notify)
        self.assertEqual((signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)), before)
        return code

    def test_sigint_and_sigterm_stop_cleanly_and_save_state(self):
        for signum in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=signum.name):
                calls = []

                def cycle():
                    calls.append(1)
                    signal.raise_signal(signum)
                    return ["last"]

                self.assertEqual(self.run_with_signal(signum, cycle), 0)
                self.assertEqual(len(calls), 1)  # no second cycle after the signal
                self.assertEqual(self.data("watcher.last_exit.json")["reason"], signum.name)
                self.assertFalse(source_monitor.is_running(self.root / "data" / "watcher.pid"))
                self.assertEqual(logging.getLogger("watcher").handlers, [])

    def test_a_signal_during_a_hung_cycle_does_not_wait_for_it(self):
        fn, _ = hang(self)
        slow = dataclasses.replace(self.fast, cycle_timeout_seconds=30)
        timer = threading.Timer(0.2, signal.raise_signal, [signal.SIGTERM])
        timer.start()
        self.addCleanup(timer.cancel)
        started = time.monotonic()
        with mock.patch.object(source_monitor, "SHUTDOWN_GRACE", 0.3):
            code = source_monitor.run_loop("watcher", fn, slow, notify=self.notify)
        self.assertEqual(code, 0)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(self.data("watcher.last_exit.json")["reason"], "SIGTERM")

    def test_state_files_are_never_left_half_written_on_exit(self):
        self.run_with_signal(signal.SIGTERM, lambda: signal.raise_signal(signal.SIGTERM) or [])
        self.assertEqual([p.name for p in (self.root / "data").rglob("*.tmp")], [])


class HeartbeatTests(Base):
    T0 = NOW.timestamp() + 7200

    def setUp(self):
        super().setUp()
        self.settings = dataclasses.replace(self.settings, telegram_bot_token="123:secret",
                                            telegram_chat_id="42")
        self.sent = []
        for name in healthcheck.DAEMONS:
            lock = PidLock(self.root / "data" / f"{name}.pid")
            lock.__enter__()
            self.addCleanup(lock.__exit__)
            os.utime(self.root / "data" / f"{name}.pid", (time.time() - 5,) * 2)
            save_json(self.root / "data" / f"{name}.heartbeat.json", {"ts": time.time(), "error": None})

    def tick(self, offset, notify=None):
        return healthcheck.cycle(self.settings, notify or (lambda s, text: self.sent.append(text)),
                                 now=self.T0 + offset)

    def beats(self):
        return [t for t in self.sent if "HEARTBEAT" in t]

    def test_first_cycle_only_sets_the_baseline(self):
        self.tick(0)
        self.assertEqual(self.beats(), [])
        self.assertTrue((self.root / "data" / "telegram_heartbeat.json").exists())

    def test_fires_every_two_hours_and_not_in_between(self):
        self.tick(0)
        self.tick(7199)
        self.assertEqual(self.beats(), [])
        self.tick(7200)
        self.tick(7260)
        self.assertEqual(len(self.beats()), 1)
        self.tick(7200 * 2)
        self.assertEqual(len(self.beats()), 2)

    def test_it_survives_a_restart_without_repeating_or_skipping(self):
        self.tick(0)
        self.tick(7200)
        self.tick(7300)  # same state file, as after a daemon restart
        self.assertEqual(len(self.beats()), 1)

    def test_interval_is_configurable_and_zero_disables_it(self):
        self.settings = dataclasses.replace(self.settings, telegram_heartbeat_minutes=10)
        self.tick(0)
        self.tick(600)
        self.assertEqual(len(self.beats()), 1)
        self.settings = dataclasses.replace(self.settings, telegram_heartbeat_minutes=0)
        self.tick(100000)
        self.assertEqual(len(self.beats()), 1)

    def test_without_telegram_nothing_is_sent_and_nothing_breaks(self):
        self.settings = dataclasses.replace(self.settings, telegram_bot_token="", telegram_chat_id="")
        self.tick(0)
        self.tick(7200)
        self.assertEqual(self.sent, [])

    def test_a_failed_heartbeat_is_retried_next_cycle_and_never_logs_the_token(self):
        def broken(settings, text):
            if "HEARTBEAT" in text:
                raise OSError("https://api.telegram.org/bot123:secret/sendMessage")

        self.tick(0, broken)
        log = self.tick(7200, broken)
        self.assertNotIn("secret", " ".join(log))
        self.tick(7260)
        self.assertEqual(len(self.beats()), 1)

    def test_summary_has_uptime_cycles_breaker_recoveries_and_sends(self):
        started = self.T0 - (25 * 3600)
        watcher = Stats(self.root / "data" / "stats" / "watcher.json", clock=lambda: started)
        watcher.inc("cycles_ok", 3)
        watcher.inc("cycles_failed")
        watcher.inc("cycles_timeout", 2)
        Stats(self.root / "data" / "stats" / "runner.json").inc("breaker_recovered", 5)
        history = History(self.root / "data" / "history.db")
        for i in range(2):
            history.mark(history.reserve({"market": f"m{i}", "note": "n", "links": []}, NOW), "sent")
        history.reserve({"market": "pending", "note": "n", "links": []}, NOW)  # not a completed send
        self.tick(0)
        self.tick(7200)
        text = self.beats()[0]
        for part in ("1d 3h", "ciclos ok 3", "fallidos 1", "timeouts 2", "5 recuperados", "envíos 2"):
            self.assertIn(part, text)
        self.assertLess(len(text), 300)

    def test_summary_with_no_history_or_stats_does_not_crash(self):
        self.tick(0)
        self.tick(7200)
        self.assertIn("envíos 0", self.beats()[0])
        self.assertFalse((self.root / "data" / "history.db").exists())  # reading must not create it

    def test_error_already_alerted_by_the_watchdog_is_not_sent_twice(self):
        save_json(self.root / "data" / "watcher.heartbeat.json",
                  {"ts": time.time(), "error": "CycleTimeout: cycle exceeded 45s", "alerted": True})
        self.tick(0)
        self.assertEqual([t for t in self.sent if "CycleTimeout" in t], [])
        save_json(self.root / "data" / "watcher.heartbeat.json",
                  {"ts": time.time(), "error": "OSError: boom", "alerted": False})
        self.tick(60)
        self.assertEqual(len([t for t in self.sent if "boom" in t]), 1)


class Config(Base):
    def test_defaults_are_45s_and_2h(self):
        settings = load_settings(self.root, environ=ENV)
        self.assertEqual((settings.cycle_timeout_seconds, settings.telegram_heartbeat_minutes), (45, 120))

    def test_values_are_configurable_and_validated(self):
        got = load_settings(self.root, environ={**ENV, "CYCLE_TIMEOUT_SECONDS": "90",
                                                "TELEGRAM_HEARTBEAT_MINUTES": "0"})
        self.assertEqual((got.cycle_timeout_seconds, got.telegram_heartbeat_minutes), (90, 0))
        with self.assertRaises(ConfigError):
            load_settings(self.root, environ={**ENV, "CYCLE_TIMEOUT_SECONDS": "1"})
        with self.assertRaises(ConfigError):
            load_settings(self.root, environ={**ENV, "TELEGRAM_HEARTBEAT_MINUTES": "-5"})


if __name__ == "__main__":
    unittest.main()
