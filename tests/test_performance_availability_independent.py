"""Fabricated availability reporting, not an assessment of real people."""
from __future__ import annotations

import argparse
import ast
import copy
import json
import sqlite3
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / "src/ascend"


def isolated_functions(path, names, namespace):
    """Load only selected declarations; never import real provider modules."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    body = [
        node for node in tree.body
        if (isinstance(node, ast.FunctionDef) and node.name in names)
        or (isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id in names
            for target in node.targets
        ))
    ]
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), namespace)
    return namespace


class TestFabricatedAvailability(unittest.TestCase):
    def setUp(self):
        self.date = datetime.now().strftime("%Y-%m-%d")
        self.snapshot = isolated_functions(
            ROOT / "integrations/snapshot.py",
            {"take_snapshot", "_WEIGHTS", "_MAX_SCORE"},
            dict(globals(), os=types.SimpleNamespace(
                environ={"FIXTURE_ONLY": "synthetic-placeholder"})),
        )
        self.report = isolated_functions(
            ROOT / "commands/report.py",
            {"_aggregate_metrics", "_compute_velocity", "_compute_momentum",
             "_member_status", "_PERFORMANCE_SOURCE_KEYS", "_AVAILABILITY_STATES",
             "_performance_availability", "_performance_activity", "_measured",
             "cmd_report_performance"},
            dict(globals()),
        )

    def take(self, github, skip_linear=False):
        modules = {
            name: types.ModuleType(name)
            for name in ("ascend", "ascend.integrations",
                         "ascend.integrations.github", "ascend.integrations.linear",
                         "ascend.integrations.codestats")
        }
        modules["ascend.integrations.github"].compute_flow_metrics = lambda _: {}
        modules["ascend.integrations.codestats"].test_ratio = lambda _: 0.0
        linear = modules["ascend.integrations.linear"]
        linear.get_effective_team_ids = lambda _: ["fixture-team"]
        class ObservedIssues(list):
            coverage_complete = True

        linear.fetch_member_issues = lambda *args: ObservedIssues()
        linear.bug_share = lambda _: 0.0
        linear.count_reopened = lambda *args: 0
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(
                "CREATE TABLE performance_snapshots "
                "(id INTEGER PRIMARY KEY,member_id,date,source,metrics,score)"
            )
            with patch.dict(sys.modules, modules):
                self.snapshot["take_snapshot"](
                    1, "fixture-actor", "fixture-handle", conn,
                    types.SimpleNamespace(linear_api_key_env="FIXTURE_ONLY"),
                    date_str=self.date,
                    gh_data_all={"fixture-handle": github},
                    skip_linear=skip_linear,
                )
            row = dict(conn.execute(
                "SELECT date,source,metrics,score FROM performance_snapshots"
            ).fetchone())
            row["metrics"] = json.loads(row["metrics"])
            return row
        finally:
            conn.close()

    @staticmethod
    def empty():
        return {"error": None, "coverage_complete": True, "commits": [],
                "prs": {"open": [], "merged": []}, "reviews_given": 0,
                "coauthored_commits": 0}

    def render(self, row):
        captured = []
        self.report.update(
            _get_conn=lambda: types.SimpleNamespace(close=lambda: None),
            _resolve_member=lambda *args: {"id": 1, "name": "fixture-actor"},
            _date_range=lambda _: (self.date, self.date),
            _get_snapshots=lambda *args: [row],
            _get_meetings=lambda *args: [],
            _get_open_items=lambda *args: [],
            _get_flags=lambda *args: [],
            log_operation=lambda *args, **kwargs: None,
            render_output=lambda data, **kwargs: captured.append(data),
        )
        self.report["cmd_report_performance"](
            argparse.Namespace(member="fixture-actor", team=None, json=True, copy=False))
        return captured[0]

    def assert_missing_trends(self, result):
        self.assertEqual(result["status"], "Unknown")
        for key in ("velocity", "momentum", "avg_score"):
            self.assertIsNone(result[key])

    def test_genuinely_observed_zero_and_existing_cap(self):
        row = self.take(self.empty())
        self.assertEqual(row["metrics"]["source_availability"],
                         {"github": "observed", "linear": "observed"})
        result = self.render(row)
        self.assertEqual((result["metrics"]["commits_count"],
                          result["metrics"]["issues_completed"], result["avg_score"]),
                         (0, 0, 0))
        github = self.empty()
        github["prs"]["merged"] = [{} for _ in range(25)]
        capped = self.take(github)
        self.assertEqual((capped["metrics"]["prs_merged"], capped["score"]), (25, 100))
        self.assertEqual(self.render(capped)["metrics"]["prs_merged"], 25)

    def test_unavailable_source_preserves_observed_other_zero(self):
        row = self.take({"error": "FIXTURE_ERROR_CANARY"})
        self.assertEqual(row["metrics"]["source_availability"],
                         {"github": "unavailable", "linear": "observed"})
        result = self.render(row)
        self.assertIsNone(result["metrics"]["commits_count"])
        self.assertEqual(result["metrics"]["issues_completed"], 0)
        self.assert_missing_trends(result)
        self.assertNotIn("FIXTURE_ERROR_CANARY", json.dumps(row))
        self.assertNotIn("FIXTURE_ERROR_CANARY", json.dumps(result))

    def test_skipped_and_legacy_sources_remain_unknown(self):
        row = self.take(self.empty(), skip_linear=True)
        self.assertEqual(row["metrics"]["source_availability"],
                         {"github": "observed", "linear": "skipped"})
        result = self.render(row)
        self.assertEqual(result["metrics"]["commits_count"], 0)
        self.assertIsNone(result["metrics"]["issues_completed"])
        self.assert_missing_trends(result)
        legacy = copy.deepcopy(row)
        legacy["metrics"].pop("source_availability")
        result = self.render(legacy)
        self.assertIsNone(result["metrics"]["commits_count"])
        self.assertIsNone(result["metrics"]["issues_completed"])
        self.assert_missing_trends(result)


if __name__ == "__main__":
    unittest.main()
