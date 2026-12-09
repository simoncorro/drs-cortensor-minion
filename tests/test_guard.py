import datetime as dt
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from config.settings import ConfigError, Settings, load_settings
from core import runner
from core.guard import History, Rejected, check, fingerprint
from core.source_monitor import PidLock, save_json
from scripts import healthcheck

NOW = dt.datetime(2030, 1, 1, 12, 0, tzinfo=dt.timezone.utc)
ENV = {"API_KEY": "k-123", "SUBMIT_URL": "https://api.test/submit",
       "MARKETS_URL": "https://api.test/markets", "SOURCE_URLS": "https://a.test/x, https://b.test/y"}


def cand(**over):
    return {"id": "c1", "market": "m1", "note": "Bill passed on 2030-01-01", "links": ["https://a.test/x"],
            "impact": 0.5, "expected_value": 10, **over}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.settings = Settings(root=self.root, api_key="k", submit_url="https://api.test/submit",
                                 markets_url="https://api.test/markets", source_urls=("https://a.test/x",),
                                 min_impact=0.2, max_per_hour=10, max_per_market=10, poll_seconds=60)

    def draft(self, name, folder="inbox", **over):
        path = self.root / folder / f"{name}.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(cand(id=name, **over)), "utf-8")
        return path


class DuplicateTests(Base):
    def test_second_reservation_of_same_content_is_blocked_after_reopening(self):
        History(self.root / "h.db").reserve(cand(), NOW)
        with self.assertRaisesRegex(Rejected, "duplicate"):
            History(self.root / "h.db").reserve(cand(), NOW)

    def test_cosmetic_changes_do_not_evade_the_hash(self):
        other = cand(id="c2", note="  bill   PASSED on 2030-01-01\n", impact=0.9, expected_value=99,
                     links=["https://a.test/x", "https://a.test/x"])
        self.assertEqual(fingerprint(cand()), fingerprint(other))

    def test_different_market_is_not_a_duplicate(self):
        self.assertNotEqual(fingerprint(cand()), fingerprint(cand(market="m2")))

    def test_live_never_sends_the_same_content_twice(self):
        sent = []
        send = lambda settings, payload, key: sent.append(key) or 200
        self.draft("a", "candidates")
        self.draft("b", "candidates")
        runner.live(self.settings, send, NOW)
        self.draft("a", "candidates")
        runner.live(self.settings, send, NOW)
        self.assertEqual(len(sent), 1)

    def test_unknown_outcome_stays_blocked(self):
        calls = []

        def send(settings, payload, key):
            calls.append(key)
            raise TimeoutError("no answer")

        self.draft("a", "candidates")
        runner.live(self.settings, send, NOW)
        runner.live(self.settings, send, NOW)
        self.assertEqual(len(calls), 1)

    def test_server_error_stays_blocked_but_clear_rejection_can_be_retried(self):
        for status, expected_calls in ((500, 1), (409, 1), (400, 2)):
            with self.subTest(status=status):
                (self.root / "data" / "history.db").unlink(missing_ok=True)
                calls = []
                send = lambda s, p, k, status=status: calls.append(k) or status
                self.draft("a", "candidates")
                runner.live(self.settings, send, NOW)
                runner.live(self.settings, send, NOW)
                self.assertEqual(len(calls), expected_calls)


class ImpactTests(Base):
    def test_below_minimum_is_rejected(self):
        with self.assertRaisesRegex(Rejected, "impact"):
            check(cand(impact=0.19), 0.2)

    def test_exact_minimum_passes(self):
        check(cand(impact=0.2), 0.2)

    def test_non_numeric_impact_is_rejected(self):
        for bad in (None, "0.9", True, float("nan"), float("inf")):
            with self.subTest(bad=bad), self.assertRaises(Rejected):
                check(cand(impact=bad), 0.2)

    def test_malformed_candidate_is_rejected(self):
        for bad in (cand(market=""), cand(note="", links=[]), cand(links="https://a.test"), [], cand(note=5)):
            with self.subTest(bad=bad), self.assertRaises(Rejected):
                check(bad, 0.2)

    def test_low_impact_is_never_sent(self):
        sent = []
        self.draft("a", "candidates", impact=0.01)
        out = runner.live(self.settings, lambda *a: sent.append(a) or 200, NOW)
        self.assertEqual(sent, [])
        self.assertIn("impact", out[0]["skipped"])


class DryRunTests(Base):
    def test_dry_run_writes_reviewable_payload_and_records_nothing(self):
        self.draft("a")
        self.draft("low", impact=0.01, note="other 2030-01-01")
        runner.dry_run(self.settings, NOW)
        files = list((self.root / "candidates").glob("*.json"))
        self.assertEqual(len(files), 1)
        self.assertEqual(json.loads(files[0].read_text("utf-8"))["market"], "m1")
        self.assertEqual(History(self.root / "data" / "history.db").sends(), [])

    def test_broken_json_does_not_stop_the_batch(self):
        self.draft("a")
        (self.root / "inbox" / "broken.json").write_text("{", "utf-8")
        out = runner.dry_run(self.settings, NOW)
        self.assertEqual([bool(r.get("ready")) for r in out].count(True), 1)
        self.assertEqual(len(out), 2)

    def test_stop_file_halts_live(self):
        self.draft("a", "candidates")
        (self.root / "STOP").write_text("", "utf-8")
        sent = []
        runner.live(self.settings, lambda *a: sent.append(a) or 200, NOW)
        self.assertEqual(sent, [])

    def test_cli_defaults_to_dry_run(self):
        self.assertFalse(runner.parse_args([]).live)
        self.assertTrue(runner.parse_args(["--live"]).live)


class TelegramTests(Base):
    def setUp(self):
        super().setUp()
        self.settings = self.settings.__class__(
            **{**vars(self.settings), "telegram_bot_token": "123:secret", "telegram_chat_id": "42"})
        self.sent = []
        for name in healthcheck.DAEMONS:
            lock = PidLock(self.root / "data" / f"{name}.pid")
            lock.__enter__()
            self.addCleanup(lock.__exit__)
            os.utime(self.root / "data" / f"{name}.pid", (time.time() - 5,) * 2)
            self.beat(name)

    def beat(self, name, error=None):
        save_json(self.root / "data" / f"{name}.heartbeat.json", {"ts": time.time(), "error": error})

    def run_cycle(self):
        return healthcheck.cycle(self.settings, lambda settings, text: self.sent.append(text))

    def test_alerts_once_per_new_error_and_again_after_recovery(self):
        self.run_cycle()
        self.assertEqual(self.sent, [])
        for error in ("boom", "boom", "other", None, "boom"):
            self.beat("watcher", error)
            self.run_cycle()
        self.assertEqual(len(self.sent), 3)
        self.assertIn("watcher", self.sent[0])
        self.assertIn("boom", self.sent[0])
        health = json.loads((self.root / "data" / "health.json").read_text("utf-8"))
        self.assertFalse(health["healthy"])

    def test_source_monitor_errors_alert_too_without_query_strings(self):
        self.beat("source_monitor", "https://a.test/x?token=abc: HTTPError")
        self.run_cycle()
        self.assertIn("source_monitor", self.sent[0])
        self.assertNotIn("abc", self.sent[0])

    def test_failed_message_is_retried_and_never_logs_the_token(self):
        self.beat("watcher", "boom")

        def broken(settings, text):
            raise OSError("https://api.telegram.org/bot123:secret/sendMessage")

        log = healthcheck.cycle(self.settings, broken)
        self.assertNotIn("secret", " ".join(log))
        self.run_cycle()
        self.assertEqual(len(self.sent), 1)

    def test_heartbeat_left_by_a_previous_run_does_not_alert(self):
        save_json(self.root / "data" / "watcher.heartbeat.json", {"ts": time.time() - 9999, "error": "old"})
        self.run_cycle()
        self.assertEqual(self.sent, [])

    def test_dead_daemon_alerts(self):
        other = self.root / "elsewhere"
        self.settings = self.settings.__class__(**{**vars(self.settings), "root": other})
        self.run_cycle()
        self.assertIn("not running", self.sent[0])

    def test_without_telegram_nothing_is_sent(self):
        self.settings = self.settings.__class__(**{**vars(self.settings), "telegram_bot_token": ""})
        self.beat("watcher", "boom")
        self.run_cycle()
        self.assertEqual(self.sent, [])


class SettingsTests(Base):
    def test_telegram_is_optional_but_needs_both_values(self):
        self.assertEqual(load_settings(self.root, environ=ENV).telegram_bot_token, "")
        full = load_settings(self.root, environ={**ENV, "TELEGRAM_BOT_TOKEN": "123:secret",
                                                 "TELEGRAM_CHAT_ID": "42"})
        self.assertEqual(full.telegram_chat_id, "42")
        self.assertNotIn("secret", repr(full))
        for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
            with self.subTest(name=name), self.assertRaisesRegex(ConfigError, "TELEGRAM"):
                load_settings(self.root, environ={**ENV, name: "x"})

    def test_loads_complete_environment(self):
        settings = load_settings(self.root, environ=ENV)
        self.assertEqual(settings.source_urls, ("https://a.test/x", "https://b.test/y"))

    def test_every_missing_variable_is_named(self):
        with self.assertRaises(ConfigError) as ctx:
            load_settings(self.root, environ={})
        for name in ENV:
            self.assertIn(name, str(ctx.exception))

    def test_reads_dotenv_file(self):
        (self.root / ".env").write_text("".join(f"{k}={v}\n" for k, v in ENV.items()), "utf-8")
        self.assertEqual(load_settings(self.root, environ={}).api_key, "k-123")

    def test_invalid_values_abort_without_leaking_the_key(self):
        for name, value in (("SUBMIT_URL", "http://api.test"), ("MIN_IMPACT", "nan"), ("MAX_PER_HOUR", "-1"),
                            ("POLL_SECONDS", "0"), ("API_KEY", "change-me")):
            with self.subTest(name=name), self.assertRaises(ConfigError) as ctx:
                load_settings(self.root, environ={**ENV, name: value})
            self.assertIn(name, str(ctx.exception))
            self.assertNotIn("k-123", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
