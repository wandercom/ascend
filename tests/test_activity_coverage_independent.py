"""Offline activity reports for empty, partial and cached reads."""

import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ascend.integrations import github as activity


START = datetime(2026, 1, 1, tzinfo=timezone.utc)
END = START + timedelta(days=1)
HANDLE = "fixture-01"
SLUG = "sample/widget"


def request(number, merged_at=None):
    return {
        "number": number,
        "author": {"login": HANDLE},
        "mergedAt": merged_at.isoformat() if merged_at else None,
    }


class TestActivityCoverage(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(TemporaryDirectory())
        self.replies = {"log": ("", "", 0), "open": ("[]", "", 0), "merged": ("[]", "", 0)}
        self.enterContext(patch.object(activity, "_pr_cache", {}))
        runner = patch.object(activity, "_run_cmd", side_effect=self.read)
        self.run_command = self.enterContext(runner)

    def read(self, cmd, **kwargs):
        if "--state" in cmd:
            return self.replies[cmd[cmd.index("--state") + 1]]
        self.assertIn("log", cmd)
        return self.replies["log"]

    def collect(self):
        return activity.fetch_member_github(
            HANDLE, self.root, "sample", START, until=END, skip_fetch=True,
        )

    def test_empty_directory(self):
        self.assertIs(self.collect()["coverage_complete"], False)
        (Path(self.root) / "widget" / ".git").mkdir(parents=True)
        self.assertIs(self.collect()["coverage_complete"], True)

    def test_failed_history_with_output(self):
        (Path(self.root) / "widget" / ".git").mkdir(parents=True)
        self.replies["log"] = ("partial history", "read failed", 1)
        self.assertIs(self.collect()["coverage_complete"], False)

    def test_partial_requests(self):
        (Path(self.root) / "widget" / ".git").mkdir(parents=True)
        replies = {"open": json.dumps([request(1)]), "merged": json.dumps([request(2, START)])}
        for failed, kept, number in (("open", "merged", 2), ("merged", "open", 1)):
            with self.subTest(failed=failed):
                activity.clear_pr_cache()
                self.replies[kept] = (replies[kept], "", 0)
                self.replies[failed] = (replies[failed], "read failed", 1)
                result = self.collect()
                self.assertIsNone(result["error"])
                self.assertIs(result["coverage_complete"], False)
                self.assertEqual(result["prs"][failed], [])
                self.assertEqual([row["number"] for row in result["prs"][kept]], [number])

    def test_invalid_lists(self):
        for state in ("open", "merged"):
            for reply in ("[{", '[{"number": 1}, null]'):
                with self.subTest(state=state, reply=reply), patch.dict(self.replies):
                    activity.clear_pr_cache()
                    self.replies[state] = (reply, "", 0)
                    result = activity.fetch_prs(SLUG, START, until=END)
                    self.assertIs(result["coverage_complete"], False)

    def test_limit_before_filtering(self):
        rows = [request(1, START), request(2, END - timedelta(seconds=1)), request(3, END)]
        rows.extend(request(i, END + timedelta(seconds=1)) for i in range(4, 101))
        self.replies["merged"] = (json.dumps(rows), "", 0)
        result = activity.fetch_prs(SLUG, START, until=END)
        self.assertEqual(len(result["merged"]), 2)
        self.assertCountEqual([row["number"] for row in result["merged"]], [1, 2])
        self.assertIs(result["coverage_complete"], False)

    def test_cached_failure(self):
        self.replies["merged"] = (json.dumps([request(1, START)]), "read failed", 1)
        first = activity.fetch_prs(SLUG, START, until=END)
        cached = activity.fetch_prs(SLUG, START, until=END)
        self.assertIs(first["coverage_complete"], False)
        self.assertIs(cached["coverage_complete"], False)
        self.assertEqual(self.run_command.call_count, 2)

    def test_changed_end(self):
        first = activity.fetch_prs(SLUG, START, until=END)
        self.assertIs(first["coverage_complete"], True)
        for end in (END - timedelta(seconds=1), None):
            with self.subTest(end=end):
                changed = activity.fetch_prs(SLUG, START, until=end)
                self.assertIs(changed["coverage_complete"], False)
        self.assertEqual(self.run_command.call_count, 2)
