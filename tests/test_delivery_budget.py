"""Rolling-24h budget guard: per-post times, dedupe (2027-01-01 fix).

Extracts _parse_utc/load_json/load_ig_post_times/recent_delivery_counts
from the staged run_daily.py by AST so the test runs against the staged
copy only, without importing the pipeline's tool modules.
"""
import ast
import datetime
import json
import pathlib
import unittest

STAGED = pathlib.Path(__file__).resolve().parent.parent / "run_daily.py"
WANTED = {"_parse_utc", "load_json", "load_ig_post_times",
          "recent_delivery_counts"}


def load_functions():
    tree = ast.parse(STAGED.read_text(encoding="utf-8"))
    nodes = [n for n in tree.body
             if isinstance(n, ast.FunctionDef) and n.name in WANTED]
    assert {n.name for n in nodes} == WANTED, "staged functions missing"
    ns = {"datetime": datetime, "json": json}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(STAGED), "exec"), ns)
    return ns


NS = load_functions()
counts = NS["recent_delivery_counts"]
NOW = datetime.datetime(2026, 12, 31, 16, 30, tzinfo=datetime.timezone.utc)


class RecentDeliveryCountsTest(unittest.TestCase):
    def test_dec31_regression_continuation_recount(self):
        # Real Dec-31 16:30Z scheduled slot: source sfv1QaRzJg8 record was
        # bumped to Dec-30 19:12Z by a continuation run, re-counting its two
        # Dec-29 posts. Guard saw 6/6 and published 0; real count was 4.
        history = {"clipped": [
            {"source_id": "sfv1QaRzJg8",
             "published_at": "2026-12-30T19:12:32+00:00",
             "instagram_post_ids": ["old1", "old2", "new1"]},
            {"source_id": "RwnN2FVaHmw",
             "published_at": "2026-12-30T22:08:50+00:00",
             "instagram_post_ids": ["new2", "new3", "new4"]},
        ]}
        post_times = {"old1": "2026-12-29T22:12:07+00:00",
                      "old2": "2026-12-29T22:21:25+00:00",
                      "new1": "2026-12-30T19:11:02+00:00"}
        self.assertEqual(counts(history, now=NOW, post_times=post_times)["instagram"], 4)
        # Without per-post evidence it stays conservative (old behavior).
        self.assertEqual(counts(history, now=NOW)["instagram"], 6)

    def test_platform_posted_at_never_ages_backwards(self):
        history = {"clipped": [{
            "published_at": "2026-12-31T10:00:00+00:00",
            "instagram_post_ids": ["a", "b"],
            "platform_posted_at": {"a": "2026-12-29T10:00:00+00:00",
                                   "b": "2026-12-31T09:00:00+00:00"},
        }]}
        self.assertEqual(counts(history, now=NOW)["instagram"], 1)

    def test_duplicate_id_across_records_counts_once_earliest(self):
        history = {"clipped": [
            {"published_at": "2026-12-31T10:00:00+00:00",
             "instagram_post_ids": ["a"]},
            {"published_at": "2026-12-29T10:00:00+00:00",
             "instagram_post_ids": ["a"]},
        ]}
        self.assertEqual(counts(history, now=NOW)["instagram"], 0)

    def test_date_only_legacy_stays_conservative(self):
        history = {"clipped": [
            {"date": "2026-12-31", "instagram_post_ids": ["a", "b"]},
            {"date": "2026-12-28", "instagram_post_ids": ["c"]},
        ]}
        self.assertEqual(counts(history, now=NOW)["instagram"], 2)

    def test_jan1_slot_window_clear(self):
        history = {"clipped": [
            {"published_at": "2026-12-30T22:08:50+00:00",
             "instagram_post_ids": ["a", "b", "c"]}]}
        jan1 = datetime.datetime(2027, 1, 1, 16, 30,
                                 tzinfo=datetime.timezone.utc)
        self.assertEqual(counts(history, now=jan1)["instagram"], 0)

    def test_other_platforms_unchanged(self):
        history = {"clipped": [{
            "published_at": "2026-12-31T10:00:00+00:00",
            "youtube_post_ids": ["y1"], "tiktok_post_ids": [],
            "instagram_post_ids": ["i1"]}]}
        self.assertEqual(counts(history, now=NOW),
                         {"youtube": 1, "instagram": 1, "tiktok": 0})


if __name__ == "__main__":
    unittest.main()
