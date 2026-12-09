import datetime as dt
import unittest

from core import runner
from core.guard import History, Rejected
from core.priority import Limiter, order

from .test_guard import NOW, Base, cand

HOUR = dt.timedelta(hours=1)


class OrderTests(unittest.TestCase):
    def test_highest_expected_value_first(self):
        items = [cand(id="low", expected_value=1), cand(id="high", expected_value=50),
                 cand(id="mid", expected_value=7)]
        self.assertEqual([c["id"] for c in order(items)], ["high", "mid", "low"])

    def test_ties_are_deterministic(self):
        self.assertEqual([c["id"] for c in order([cand(id="b"), cand(id="a")])], ["a", "b"])


class LimiterTests(Base):
    def test_hourly_quota_is_a_rolling_window(self):
        history, limiter = History(self.root / "h.db"), Limiter(2, 100)
        history.reserve(cand(note="1"), NOW, limiter)
        history.reserve(cand(note="2", market="m2"), NOW, limiter)
        with self.assertRaisesRegex(Rejected, "hour"):
            history.reserve(cand(note="3", market="m3"), NOW + HOUR - dt.timedelta(seconds=1), limiter)
        history.reserve(cand(note="3", market="m3"), NOW + HOUR, limiter)

    def test_market_quota_does_not_expire(self):
        history, limiter = History(self.root / "h.db"), Limiter(100, 1)
        history.reserve(cand(note="1"), NOW, limiter)
        with self.assertRaisesRegex(Rejected, "market"):
            history.reserve(cand(note="2"), NOW + 48 * HOUR, limiter)
        history.reserve(cand(note="2", market="m2"), NOW, limiter)

    def test_rejected_reservation_leaves_no_trace(self):
        history = History(self.root / "h.db")
        with self.assertRaises(Rejected):
            history.reserve(cand(), NOW, Limiter(0, 5))
        self.assertEqual(history.sends(), [])

    def test_live_spends_the_quota_on_the_best_candidates_across_runs(self):
        self.settings = self.settings.__class__(**{**vars(self.settings), "max_per_hour": 2})
        for name, value in (("a", 1), ("b", 9), ("c", 5)):
            self.draft(name, "candidates", expected_value=value, note=f"{name} 2030-01-01")
        sent = []
        send = lambda s, payload, key: sent.append(payload["note"][0]) or 200
        runner.live(self.settings, send, NOW)
        runner.live(self.settings, send, NOW)
        self.assertEqual(sent, ["b", "c"])

    def test_dry_run_applies_the_same_quota(self):
        self.settings = self.settings.__class__(**{**vars(self.settings), "max_per_market": 1})
        self.draft("a", expected_value=1, note="a")
        self.draft("b", expected_value=2, note="b")
        out = runner.dry_run(self.settings, NOW)
        self.assertEqual([r["candidate"] for r in out if r.get("ready")], ["b"])


if __name__ == "__main__":
    unittest.main()
