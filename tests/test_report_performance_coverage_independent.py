"""Performance report output for fabricated daily snapshots."""
from __future__ import annotations

import argparse
import sys
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_performance_availability_independent import ROOT, isolated_functions


class TestPerformanceCoverage(unittest.TestCase):
    def setUp(self):
        self.report = isolated_functions(
            ROOT / "commands/report.py",
            {"_compute_velocity", "_compute_momentum", "_member_status",
             "_PERFORMANCE_SOURCE_KEYS", "_AVAILABILITY_STATES",
             "_performance_availability", "_performance_activity", "_measured",
             "cmd_report_performance"},
            dict(globals()),
        )
        sources = self.report["_PERFORMANCE_SOURCE_KEYS"]
        self.code, = [s for s, keys in sources.items() if "commits_count" in keys]
        self.issues, = [s for s, keys in sources.items() if "issues_completed" in keys]
        self.expected_counts = {
            self.code: {"observed": 1, "unavailable": 2, "skipped": 3, "unknown": 0},
            self.issues: {"observed": 3, "unavailable": 0, "skipped": 1, "unknown": 2},
        }

    def day(self, number, code="observed", issues="observed", **counts):
        metrics = {
            "source_availability": {self.code: code, self.issues: issues},
            "commits_count": 0, "prs_merged": 0, "reviews_given": 0,
            "coauthored_commits": 0, "issues_completed": 0,
            **counts,
        }
        return {"date": f"2026-01-{number:02}", "metrics": metrics, "score": 12}

    def render(self, days, flags=(), json_mode=True):
        captured = []
        self.report.update(
            _get_conn=lambda: SimpleNamespace(close=lambda: None),
            _resolve_member=lambda *args: {"id": 1, "name": "fixture"},
            _date_range=lambda _: (days[0]["date"], days[-1]["date"]),
            _get_snapshots=lambda *args: days,
            _get_meetings=lambda *args: [],
            _get_open_items=lambda *args: [],
            _get_flags=lambda *args: list(flags),
            log_operation=lambda *args, **kwargs: None,
            render_output=lambda data, **kwargs: captured.append(data),
        )
        args = argparse.Namespace(member="1", team=None, json=json_mode, copy=False)
        today = datetime(2026, 1, 10).date()
        clock = SimpleNamespace(days_ago=lambda n: (today - timedelta(days=n)).isoformat())
        with patch.dict(sys.modules, {"ascend.worktime": clock}):
            self.report["cmd_report_performance"](args)
        result, = captured
        return result

    def mixed_days(self):
        return [
            self.day(1),
            self.day(2, code="unavailable"),
            self.day(3, code="unavailable"),
            self.day(4, code="skipped", issues="skipped"),
            self.day(5, code="skipped", issues="unknown"),
            self.day(6, code="skipped", issues="unknown"),
        ]

    def test_availability_counts(self):
        result = self.render(self.mixed_days())
        self.assertIn("source_availability", result)
        self.assertEqual(result["source_availability"], self.expected_counts)

    def test_text_availability(self):
        text = self.render(self.mixed_days(), json_mode=False)
        for source, counts in self.expected_counts.items():
            prefix = f"- {source} snapshot availability: "
            self.assertIn(prefix, text)
            summary = text.split(prefix, 1)[1].splitlines()[0]
            expected = [f"{state}: {count}" for state, count in counts.items()]
            self.assertCountEqual(summary.split(", "), expected)

    def assert_incomplete(self, result):
        self.assertEqual(result["status"], "Unknown")
        for key in ("avg_score", "velocity", "momentum"):
            self.assertIsNone(result[key])

    def check_invalid_count(self, value):
        for source, key in ((self.code, "commits_count"), (self.code, "prs_opened"),
                            (self.issues, "issues_completed"), (self.issues, "issues_in_progress")):
            with self.subTest(key=key, value=value):
                result = self.render([self.day(1, **{key: value})])
                self.assertEqual(result["source_availability"][source], {
                    "observed": 0, "unavailable": 0, "skipped": 0, "unknown": 1,
                })
                self.assertIsNone(result["metrics"][key])
                self.assert_incomplete(result)

    def test_boolean_counts(self):
        self.check_invalid_count(True)
        self.check_invalid_count(False)

    def test_negative_counts(self):
        self.check_invalid_count(-1)

    def test_partial_coverage(self):
        result = self.render([
            self.day(1, commits_count=4, prs_opened=3, issues_completed=2),
            self.day(2, code="unavailable", issues_completed=5),
        ])
        for key in ("commits_count", "prs_opened", "prs_merged", "reviews_given",
                    "coauthored_commits"):
            self.assertIsNone(result["metrics"][key])
        self.assertEqual(result["metrics"]["issues_completed"], 7)
        self.assert_incomplete(result)

    def test_peak_readings(self):
        result = self.render([
            self.day(1, prs_opened=7, issues_in_progress=2),
            self.day(2, prs_opened=None),
            self.day(3, prs_opened=3, issues_in_progress=6),
        ])
        self.assertEqual(result["metrics"]["prs_opened"], 7)
        self.assertEqual(result["metrics"]["issues_in_progress"], 6)

    def test_absent_readings(self):
        result = self.render([self.day(1), self.day(2, prs_opened=None, issues_in_progress=None)])
        self.assertIsNone(result["metrics"]["prs_opened"])
        self.assertIsNone(result["metrics"]["issues_in_progress"])
        self.assertEqual(result["metrics"]["commits_count"], 0)
        self.assertEqual(result["metrics"]["issues_completed"], 0)

    def test_event_totals(self):
        result = self.render([
            self.day(1, commits_count=3, prs_merged=2, reviews_given=5,
                     coauthored_commits=1, issues_completed=4),
            self.day(2, commits_count=8, prs_merged=1, reviews_given=4,
                     coauthored_commits=3, issues_completed=2),
        ])
        self.assertEqual(result["metrics"]["commits_count"], 11)
        self.assertEqual(result["metrics"]["prs_merged"], 3)
        self.assertEqual(result["metrics"]["reviews_given"], 9)
        self.assertEqual(result["metrics"]["coauthored_commits"], 4)
        self.assertEqual(result["metrics"]["issues_completed"], 6)

    def test_incomplete_status(self):
        for flag, status in (("pto", "PTO"), ("pip", "PIP")):
            with self.subTest(flag=flag):
                result = self.render([self.day(1, issues="skipped")], flags=[flag])
                self.assertEqual(result["status"], status)
                self.assertIsNone(result["avg_score"])


if __name__ == "__main__":
    unittest.main()
