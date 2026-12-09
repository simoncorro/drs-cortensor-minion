import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import store
from core.source_monitor import load_json, save_json


class StoreCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / "state.json"


class AtomicWrite(StoreCase):
    def test_roundtrip(self):
        store.atomic_write_json(self.path, {"a": 1})
        self.assertEqual(store.load_json(self.path, None), {"a": 1})

    def test_crash_before_replace_keeps_old_file_and_leaves_no_temp(self):
        store.atomic_write_json(self.path, {"v": 1})
        with mock.patch("core.store.os.replace", side_effect=OSError("killed")):
            with self.assertRaises(OSError):
                store.atomic_write_json(self.path, {"v": 2})
        self.assertEqual(json.loads(self.path.read_text("utf-8")), {"v": 1})
        self.assertFalse([p for p in self.dir.iterdir() if p.suffix == ".tmp"])

    def test_two_writers_do_not_share_a_temp_name(self):
        seen = []
        real = store.os.replace
        with mock.patch("core.store.os.replace", side_effect=lambda s, d: (seen.append(s), real(s, d))):
            store.atomic_write_json(self.path, 1)
            store.atomic_write_json(self.path, 2)
        self.assertEqual(len(set(seen)), 2)

    def test_save_json_in_source_monitor_uses_the_atomic_writer(self):
        save_json(self.path, {"x": 1})
        save_json(self.path, {"x": 2})
        self.assertEqual(load_json(self.path, None), {"x": 2})
        self.assertTrue((self.dir / "state.json.bak").exists())


class CorruptionRecovery(StoreCase):
    def test_truncated_file_falls_back_to_last_good_backup(self):
        store.atomic_write_json(self.path, {"v": 1})
        store.atomic_write_json(self.path, {"v": 2})
        self.path.write_text('{"v": 2, "trunc', "utf-8")  # power cut mid-write
        self.assertEqual(store.load_json(self.path, None), {"v": 1})

    def test_corrupt_file_is_quarantined_not_overwritten(self):
        self.path.write_text("\x00\x00garbage", "utf-8")
        self.assertEqual(store.load_json(self.path, {"d": 0}), {"d": 0})
        self.assertFalse(self.path.exists())
        self.assertEqual(len(list(self.dir.glob("state.json.corrupt-*"))), 1)

    def test_empty_file_and_missing_file_return_default(self):
        self.assertEqual(store.load_json(self.path, "dflt"), "dflt")
        self.path.write_bytes(b"")
        self.assertEqual(store.load_json(self.path, "dflt"), "dflt")

    def test_corrupt_backup_too_returns_default(self):
        self.path.write_text("{bad", "utf-8")
        (self.dir / "state.json.bak").write_text("{bad", "utf-8")
        self.assertEqual(store.load_json(self.path, []), [])

    def test_a_corrupt_current_file_is_never_copied_over_the_good_backup(self):
        store.atomic_write_json(self.path, {"v": 1})
        store.atomic_write_json(self.path, {"v": 2})
        self.path.write_text("{bad", "utf-8")
        store.atomic_write_json(self.path, {"v": 3})
        self.path.write_text("{bad", "utf-8")
        self.assertEqual(store.load_json(self.path, None), {"v": 1})


class SeenStoreCase(StoreCase):
    def test_same_content_is_claimed_once_across_restarts(self):
        first = store.SeenStore(self.path)
        self.assertTrue(first.claim("hello  world"))
        self.assertFalse(first.claim("hello  world"))
        restarted = store.SeenStore(self.path)
        self.assertFalse(restarted.claim("hello  world"))
        self.assertTrue(restarted.claim("other"))

    def test_hash_is_sha256_of_utf8_content(self):
        import hashlib
        self.assertEqual(store.digest("ñ"), hashlib.sha256("ñ".encode()).hexdigest())
        self.assertEqual(store.digest(b"x"), store.digest("x"))

    def test_dict_content_hashes_independent_of_key_order(self):
        self.assertEqual(store.digest({"a": 1, "b": 2}), store.digest({"b": 2, "a": 1}))

    def test_survives_a_corrupted_state_file_using_backup(self):
        seen = store.SeenStore(self.path)
        seen.claim("a")
        seen.claim("b")
        self.path.write_text("{trunc", "utf-8")
        again = store.SeenStore(self.path)
        self.assertFalse(again.claim("a"))  # "a" was in the backup

    def test_bounded_keeps_the_most_recent_hashes(self):
        seen = store.SeenStore(self.path, limit=3)
        for item in "abcd":
            seen.claim(item)
        self.assertTrue(seen.claim("a"))   # evicted
        self.assertFalse(seen.claim("d"))  # still remembered

    def test_release_allows_resending_after_a_clear_refusal(self):
        seen = store.SeenStore(self.path)
        seen.claim("x")
        seen.release("x")
        self.assertTrue(seen.claim("x"))


if __name__ == "__main__":
    unittest.main()
