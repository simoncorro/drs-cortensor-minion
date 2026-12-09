"""Bounds for a 48 h run on a 4 GB machine: nothing on disk or in memory may grow without limit."""
import collections
import logging
import logging.handlers
import os
import signal
import threading
import time
import unittest
from unittest import mock

from core import notify, source_monitor, store, watcher
from tests.test_guard import Base


class LogRotation(Base):
    def test_log_files_rotate_at_5_mb_and_keep_few_backups(self):
        handler = source_monitor.log_handler(self.root / "logs" / "x.log")
        self.addCleanup(handler.close)
        self.assertIsInstance(handler, logging.handlers.RotatingFileHandler)
        self.assertEqual(handler.maxBytes, 5 * 1024 * 1024)
        self.assertLessEqual(handler.backupCount, 2)

    def test_a_flood_of_messages_stays_within_the_budget(self):
        path = self.root / "logs" / "x.log"
        handler = source_monitor.log_handler(path, max_bytes=2000, backups=2)
        log = logging.getLogger("flood")
        log.addHandler(handler)
        log.propagate = False
        self.addCleanup(log.removeHandler, handler)
        self.addCleanup(handler.close)
        for i in range(500):
            log.warning("line %04d %s", i, "x" * 60)
        files = sorted(path.parent.glob("x.log*"))
        self.assertEqual(len(files), 3)
        self.assertTrue(all(f.stat().st_size <= 2000 + 200 for f in files))

    def test_run_loop_uses_the_rotating_handler(self):
        seen = []
        stop = threading.Event()

        def cycle():
            seen.extend(type(h) for h in logging.getLogger("watcher").handlers)
            stop.set()
            return []

        source_monitor.run_loop("watcher", cycle, self.settings, stop=stop, install_signals=False)
        self.assertIn(logging.handlers.RotatingFileHandler, seen)


class WatcherMemory(Base):
    def cycle(self, ids):
        body = ("[" + ",".join(f'{{"id": "{i}"}}' for i in ids) + "]").encode()
        return watcher.cycle(self.settings, lambda url: body)

    def saved(self):
        return source_monitor.load_json(self.root / "data" / "seen_markets.json", None)

    def test_first_run_is_still_only_a_baseline(self):
        self.assertEqual(self.cycle(["a", "b"]), [])
        self.assertEqual(sorted(self.saved()), ["a", "b"])

    def test_new_markets_are_still_reported_once(self):
        self.cycle(["a"])
        self.assertEqual(self.cycle(["a", "b"]), ["NEW MARKET b"])
        self.assertEqual(self.cycle(["a", "b"]), [])

    def test_the_remembered_list_is_capped_dropping_the_oldest(self):
        with mock.patch.object(watcher, "MAX_SEEN", 5):
            self.cycle(list("abcde"))
            self.cycle(["f", "g"])
        self.assertEqual(self.saved(), ["c", "d", "e", "f", "g"])

    def test_markets_in_the_current_response_are_never_evicted(self):
        with mock.patch.object(watcher, "MAX_SEEN", 3):
            self.cycle(list("abcdefgh"))
            self.assertEqual(len(self.saved()), 8)
            self.assertEqual(self.cycle(list("abcdefgh")), [])  # no false "new market" storm

    def test_duplicates_in_a_response_are_stored_once(self):
        self.cycle(["a", "a", "b"])
        self.assertEqual(sorted(self.saved()), ["a", "b"])


class StoreBounds(Base):
    def test_quarantined_corrupt_files_are_pruned_to_the_newest_five(self):
        path = self.root / "state.json"
        for _ in range(8):
            path.write_text("{bad", "utf-8")
            store.load_json(path, None)
        self.assertEqual(len(list(self.root.glob("state.json.corrupt-*"))), 5)

    def test_stale_temp_files_from_a_killed_writer_are_removed_fresh_ones_kept(self):
        path = self.root / "state.json"
        old, fresh = self.root / "state.json.old1.tmp", self.root / "state.json.new1.tmp"
        for tmp in (old, fresh):
            tmp.write_text("x", "utf-8")
        os.utime(old, (time.time() - 7200,) * 2)
        store.atomic_write_json(path, {"a": 1})
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())

    def test_seen_store_default_cap_is_small_enough_to_rewrite_cheaply(self):
        self.assertEqual(store.SeenStore(self.root / "s.json").limit, 20_000)


class AlertThreadsAreBounded(unittest.TestCase):
    def test_a_telegram_that_never_answers_cannot_pile_up_threads(self):
        release, calls = threading.Event(), []
        self.addCleanup(release.set)
        settings = mock.Mock(telegram_bot_token="t", telegram_chat_id="c")

        def hang(_settings, _text):
            calls.append(1)
            release.wait(30)

        with mock.patch.object(notify, "ALERT_DEADLINE", 0.1), \
                self.assertLogs("notify", logging.WARNING):
            results = [notify.alert(settings, "x", hang) for _ in range(6)]
        self.assertEqual(results, [False] * 6)
        self.assertLessEqual(len(calls), 2)


class SignalListIsBounded(unittest.TestCase):
    def test_a_storm_of_signals_keeps_only_the_last_few(self):
        received = collections.deque(maxlen=3)
        stop = threading.Event()
        restore = source_monitor._install_signals(stop, received)
        try:
            for _ in range(10):
                signal.raise_signal(signal.SIGTERM)
        finally:
            restore()
        self.assertTrue(stop.is_set())
        self.assertEqual(len(received), 3)


if __name__ == "__main__":
    unittest.main()
