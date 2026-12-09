import datetime as dt
import json
import logging
import unittest

from core import runner
from core.guard import History, payload
from core.schema import PAYLOAD_SCHEMA, Field, Schema, SchemaError
from tests.test_guard import NOW, Base, cand


def ok():
    return payload(cand())


class SchemaRules(unittest.TestCase):
    def test_valid_payload_passes(self):
        PAYLOAD_SCHEMA.validate(ok())

    def test_missing_required_field(self):
        with self.assertRaisesRegex(SchemaError, "market"):
            PAYLOAD_SCHEMA.validate({"note": "n", "links": []})

    def test_wrong_types_are_rejected(self):
        for bad in ({**ok(), "market": 5}, {**ok(), "note": None}, {**ok(), "links": "https://a.test"},
                    {**ok(), "links": [1]}, {**ok(), "market": True}):
            with self.subTest(bad=bad), self.assertRaises(SchemaError):
                PAYLOAD_SCHEMA.validate(bad)

    def test_empty_values_are_rejected(self):
        for bad in ({}, {**ok(), "market": "   "}, {**ok(), "links": [""]}, {**ok(), "links": ["  "]},
                    {"market": "m", "note": "", "links": []}, {"market": "m", "note": "  ", "links": []}):
            with self.subTest(bad=bad), self.assertRaises(SchemaError):
                PAYLOAD_SCHEMA.validate(bad)

    def test_non_dict_is_rejected(self):
        for bad in (None, [], "x", 3):
            with self.subTest(bad=bad), self.assertRaises(SchemaError):
                PAYLOAD_SCHEMA.validate(bad)

    def test_unknown_fields_are_rejected_unless_allowed(self):
        with self.assertRaisesRegex(SchemaError, "surprise"):
            PAYLOAD_SCHEMA.validate({**ok(), "surprise": 1})
        Schema(PAYLOAD_SCHEMA.fields, allow_extra=True,
               at_least_one_of=PAYLOAD_SCHEMA.at_least_one_of).validate({**ok(), "surprise": 1})

    def test_every_problem_is_reported_at_once(self):
        with self.assertRaises(SchemaError) as ctx:
            PAYLOAD_SCHEMA.validate({"market": 1, "note": 2, "links": 3})
        self.assertEqual(len(ctx.exception.problems), 3)

    def test_numbers_exclude_bool_and_nan(self):
        schema = Schema((Field("score", (int, float)),))
        schema.validate({"score": 0.5})
        for bad in (True, float("nan"), float("inf"), "1"):
            with self.subTest(bad=bad), self.assertRaises(SchemaError):
                schema.validate({"score": bad})

    def test_optional_field_may_be_absent_but_not_wrong(self):
        schema = Schema((Field("tag", (str,), required=False),))
        schema.validate({})
        with self.assertRaises(SchemaError):
            schema.validate({"tag": 3})


class InvalidPayloadNeverStopsTheDaemon(Base):
    def draft_bad(self, folder):
        # passes guard.check (links are text) but would send an empty link
        return self.draft("bad", folder, links=[""], expected_value=99)

    def test_live_discards_an_invalid_payload_logs_why_and_sends_the_rest(self):
        self.draft_bad("candidates")
        self.draft("good", "candidates", market="m2", expected_value=1)
        sent = []
        with self.assertLogs("runner", logging.WARNING) as logs:
            out = runner.live(self.settings, lambda s, body, key: sent.append(body) or 200, NOW)
        self.assertEqual([b["market"] for b in sent], ["m2"])
        self.assertIn("invalid payload", out[0]["skipped"])
        self.assertIn("bad", logs.output[0])
        self.assertEqual(out[1]["http"], 200)

    def test_invalid_payload_consumes_no_quota_and_is_not_recorded(self):
        self.draft_bad("candidates")
        with self.assertLogs("runner", logging.WARNING):
            runner.live(self.settings, lambda *a: 200, NOW)
        self.assertEqual(History(self.root / "data" / "history.db").sends(), [])

    def test_review_mode_skips_it_too(self):
        self.draft_bad("inbox")
        with self.assertLogs("runner", logging.WARNING):
            out = runner.dry_run(self.settings, NOW)
        self.assertIn("invalid payload", out[0]["skipped"])
        self.assertFalse((self.root / "candidates").exists())


if __name__ == "__main__":
    unittest.main()
