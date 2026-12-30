"""Offline checks for GitHub activity coverage and attribution."""

import json
import subprocess
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ascend.integrations import github


START = datetime(2026, 1, 1, tzinfo=timezone.utc)
END = START + timedelta(days=1)
SLUG = "sample/widget"
MEMBERS = [{"github": "aria"}, {"github": "brin"}]


def pr(number, merged_at=None):
    return {
        "number": number,
        "author": {"login": "aria"},
        "mergedAt": merged_at.isoformat() if merged_at else None,
    }


class TestActivityCollection(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = directory.name
        (Path(self.root) / "widget" / ".git").mkdir(parents=True)
        self.rows = {"open": [], "merged": []}
        self.history = ""
        self.failed = None
        cache = patch.object(github, "_pr_cache", {})
        cache.start()
        self.addCleanup(cache.stop)
        runner = patch.object(github.subprocess, "run", side_effect=self.respond)
        self.run_command = runner.start()
        self.addCleanup(runner.stop)

    def respond(self, cmd, **kwargs):
        if cmd[0] == "git" and cmd[3] == "log":
            query = "log"
            stdout = self.history
        elif cmd[:3] == ["gh", "pr", "list"]:
            self.assertEqual(cmd[cmd.index("--limit") + 1], "100")
            query = cmd[cmd.index("--state") + 1]
            stdout = json.dumps(self.rows[query])
        else:
            self.fail(f"Unexpected command: {cmd}")
        if query == self.failed:
            return subprocess.CompletedProcess(cmd, 1, stdout, "read failed")
        return subprocess.CompletedProcess(cmd, 0, stdout, "")

    def collect(self):
        return github.fetch_all_github(
            MEMBERS, self.root, "sample", START, until=END, skip_fetch=True,
        )

    def test_exhausted_timeout(self):
        cmd = ["git", "log"]
        self.run_command.side_effect = subprocess.TimeoutExpired(cmd, 5)
        self.assertEqual(github._run_cmd(cmd, timeout=5, max_retries=1), ("", "timeout", 1))
        self.assertEqual(self.run_command.call_count, 2)

    def test_empty_history_is_complete(self):
        activity = self.collect()
        for member in ("aria", "brin"):
            self.assertEqual(activity[member]["commits"], [])
            self.assertIs(activity[member]["coverage_complete"], True)

    def test_failed_history_keeps_prs_but_marks_both_members_incomplete(self):
        self.failed = "log"
        self.rows["open"] = [pr(1)]
        self.rows["merged"] = [pr(2, START)]
        activity = self.collect()
        self.assertIs(activity["aria"]["coverage_complete"], False)
        self.assertIs(activity["brin"]["coverage_complete"], False)
        self.assertEqual([p["number"] for p in activity["aria"]["prs"]["open"]], [1])
        self.assertEqual([p["number"] for p in activity["aria"]["prs"]["merged"]], [2])

    def test_failed_open_keeps_merged(self):
        self.failed = "open"
        self.rows["merged"] = [pr(2, START)]
        result = github.fetch_prs(SLUG, START, until=END)
        self.assertIs(result["coverage_complete"], False)
        self.assertEqual(result["open"], [])
        self.assertEqual([p["number"] for p in result["merged"]], [2])

    def test_failed_merged_with_valid_empty_json_keeps_open(self):
        self.failed = "merged"
        self.rows["open"] = [pr(1)]
        result = github.fetch_prs(SLUG, START, until=END)
        self.assertIs(result["coverage_complete"], False)
        self.assertEqual(result["merged"], [])
        self.assertEqual([p["number"] for p in result["open"]], [1])

    def test_each_query_must_return_fewer_than_100_rows(self):
        for state in ("open", "merged"):
            for count, complete in ((99, True), (100, False)):
                with self.subTest(state=state, count=count):
                    github.clear_pr_cache()
                    self.rows = {"open": [], "merged": []}
                    merged_at = START if state == "merged" else None
                    self.rows[state] = [pr(i + 1, merged_at) for i in range(count)]
                    result = github.fetch_prs(SLUG, START, until=END)
                    self.assertEqual(len(result[state]), count)
                    self.assertIs(result["coverage_complete"], complete)

    def test_cached_coverage_requires_same_end(self):
        self.rows["merged"] = [pr(1, END)]
        first = github.fetch_prs(SLUG, START, until=END)
        same = github.fetch_prs(SLUG, START, until=END)
        longer = github.fetch_prs(SLUG, START, until=END + timedelta(days=1))
        self.assertEqual(self.run_command.call_count, 2)
        self.assertIs(first["coverage_complete"], True)
        self.assertIs(same["coverage_complete"], True)
        self.assertIs(longer["coverage_complete"], False)
        self.assertEqual([p["number"] for p in longer["merged"]], [1])

    def test_boundary_merges_belong_only_to_window_starting_at_merge(self):
        self.rows["merged"] = [pr(1, START), pr(2, END)]
        first = github.fetch_prs(SLUG, START, until=END)
        second = github.fetch_prs(SLUG, END, until=END + timedelta(days=1))
        self.assertEqual([p["number"] for p in first["merged"]], [1])
        self.assertEqual([p["number"] for p in second["merged"]], [2])

    def test_only_other_member_gets_coauthor_credit(self):
        self.history = "\x1e" + "\x1f".join([
            "abcdef12", "Aria", "aria@example.test", "Add widget",
            START.isoformat(), str(int(START.timestamp())),
            "Co-authored-by: Aria <aria@example.test>\n"
            "Co-authored-by: Brin <brin@example.test>\n",
        ])
        activity = self.collect()
        self.assertEqual([c["hash"] for c in activity["aria"]["commits"]], ["abcdef12"])
        self.assertEqual(activity["aria"]["coauthored_commits"], 0)
        self.assertEqual(activity["brin"]["coauthored_commits"], 1)

    def test_only_other_member_gets_review_credit(self):
        row = pr(1)
        row["latestReviews"] = [
            {"author": {"login": login}, "state": "COMMENTED"}
            for login in ("aria", "brin")
        ]
        self.rows["open"] = [row]
        activity = self.collect()
        self.assertEqual(activity["aria"]["reviews_given"], 0)
        self.assertEqual(activity["brin"]["reviews_given"], 1)
