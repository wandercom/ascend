"""Fabricated collection coverage only; no provider, network or real identity."""
from __future__ import annotations

import ast
import json
import sqlite3
import sys
import types
import unittest
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / "src/ascend/integrations"
NOW = datetime(2026, 1, 2, tzinfo=timezone.utc)
OLD = NOW - timedelta(days=30)


def declarations(file, names, namespace):
    tree = ast.parse((ROOT / file).read_text(encoding="utf-8"))
    body = [
        node for node in tree.body
        if (isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names)
        or (isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id in names for target in node.targets
        ))
    ]
    exec(compile(ast.Module(body=body, type_ignores=[]), file, "exec"), namespace)
    return namespace


class FakePath:
    """One declared fabricated repository; no filesystem access."""
    name = "fixture-repo"

    def __init__(self, *_):
        pass

    def exists(self):
        return True

    def is_dir(self):
        return True

    def iterdir(self):
        return [self]

    def __truediv__(self, _):
        return self


class CollectionAvailabilityTests(unittest.TestCase):
    def linear(self):
        return declarations(
            "linear.py", {"IssueBatch", "fetch_recent_issues", "fetch_member_issues"},
            dict(globals(), _RECENT_ISSUES_QUERY="fixture",
                 _assignee_matches=lambda *_: True),
        )

    def linear_result(self, namespace, pages):
        iterator = iter(pages)
        namespace["_graphql"] = lambda *_: next(iterator)
        return namespace["fetch_member_issues"]("fixture", "fixture-team", "fixture-actor", OLD)

    def github(self):
        return declarations(
            "github.py", {"fetch_all_github", "fetch_prs", "_pr_list_complete"},
            dict(globals(), Path=FakePath,
                 codestats=types.SimpleNamespace(empty_line_stats=lambda: {}),
                 _parse_commit_records=lambda _: [],
                 _tally_reviews_given=lambda *args, **kwargs: None,
                 _tally_rework_and_foundation=lambda *_: None,
                 _parse_pr_list=lambda _: [], _is_within_window=lambda *args, **kwargs: False,
                 _pr_cache={}),
        )

    def test_linear_complete_empty_vs_failures(self):
        linear = self.linear()
        empty = {"issues": {"nodes": [], "pageInfo": {"hasNextPage": False}}}
        partial = {"issues": {"nodes": [{"state": {"name": "done"}}],
                              "pageInfo": {"hasNextPage": True, "endCursor": "fixture-cursor"}}}
        a = self.linear_result(linear, [empty])
        b = self.linear_result(linear, [None])
        c = self.linear_result(linear, [partial, None])
        self.assertEqual(list(a), [])
        self.assertIs(a.coverage_complete, True)
        self.assertIs(b.coverage_complete, False)
        self.assertIs(c.coverage_complete, False)
        self.assertEqual(len(c), 1)

    def test_failed_repository_and_complete_empty_differ(self):
        github = self.github()
        github["_run_cmd"] = lambda *args, **kwargs: ("", "FIXTURE_ERROR_CANARY", 1)
        github["fetch_prs"] = lambda *args, **kwargs: {
            "error": "FIXTURE_ERROR_CANARY", "coverage_complete": False}
        members = [{"github": "fixture-handle"}]
        failed = github["fetch_all_github"](
            members, "fixture", "fixture", OLD, skip_fetch=True)["fixture-handle"]
        github["_run_cmd"] = lambda *args, **kwargs: ("", "", 0)
        github["fetch_prs"] = lambda *args, **kwargs: {
            "error": None, "open": [], "merged": [], "coverage_complete": True}
        success = github["fetch_all_github"](
            members, "fixture", "fixture", OLD, skip_fetch=True)["fixture-handle"]
        self.assertIs(failed["coverage_complete"], False)
        self.assertIs(success["coverage_complete"], True)
        self.assertEqual(success["prs"], {"open": [], "merged": []})

        class InlinePool:
            def __init__(self, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def map(self, function, values):
                return map(function, values)

        github["concurrent"] = types.SimpleNamespace(
            futures=types.SimpleNamespace(ThreadPoolExecutor=InlinePool))
        github["_run_cmd"] = lambda cmd, **kwargs: (
            ("", "FIXTURE_ERROR_CANARY", 1) if "fetch" in cmd else ("", "", 0))
        fetch_failed = github["fetch_all_github"](
            members, "fixture", "fixture", OLD)["fixture-handle"]
        self.assertIs(fetch_failed["coverage_complete"], False)

    def test_cache_range_and_one_failed_pr_leg(self):
        github = self.github()
        calls = []
        github["_run_cmd"] = lambda *args, **kwargs: (
            calls.append("fixture-command") or ("[]", "", 0))
        recent = github["fetch_prs"]("fixture/repo", NOW)
        older = github["fetch_prs"]("fixture/repo", OLD)
        self.assertIs(recent["coverage_complete"], True)
        self.assertIs(older["coverage_complete"], False)
        self.assertEqual(len(calls), 2)
        github["_pr_cache"] = {}
        replies = iter([("", "FIXTURE_ERROR_CANARY", 1), ("[]", "", 0)])
        github["_run_cmd"] = lambda *args, **kwargs: next(replies)
        self.assertIs(github["fetch_prs"]("fixture/repo", OLD)["coverage_complete"], False)

    def test_missing_original_counters_and_failed_linear_not_observed(self):
        linear = self.linear()
        modules = {name: types.ModuleType(name) for name in (
            "ascend", "ascend.integrations", "ascend.integrations.github",
            "ascend.integrations.linear", "ascend.integrations.codestats")}
        modules["ascend.integrations.github"].compute_flow_metrics = lambda _: {}
        modules["ascend.integrations.codestats"].test_ratio = lambda _: 0.0
        service = modules["ascend.integrations.linear"]
        service.get_effective_team_ids = lambda _: ["fixture-team"]
        service.fetch_member_issues = lambda *_: self.linear_result(linear, [None])
        service.bug_share = lambda _: 0.0
        service.count_reopened = lambda *_: 0
        snapshot = declarations(
            "snapshot.py", {"take_snapshot", "_WEIGHTS", "_MAX_SCORE"},
            dict(globals(), os=types.SimpleNamespace(environ={"FIXTURE_ONLY": "fake"})))
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("CREATE TABLE performance_snapshots "
                         "(id INTEGER PRIMARY KEY,member_id,date,source,metrics,score)")
            with patch.dict(sys.modules, modules):
                snapshot["take_snapshot"](
                    1, "fixture-actor", "fixture-handle", conn,
                    types.SimpleNamespace(linear_api_key_env="FIXTURE_ONLY"),
                    date_str="2026-01-01",
                    gh_data_all={"fixture-handle": {
                        "error": None, "coverage_complete": True, "commits": [],
                        "prs": {"open": [], "merged": []}}})
            stored = json.loads(conn.execute(
                "SELECT metrics FROM performance_snapshots").fetchone()[0])
        finally:
            conn.close()
        self.assertNotEqual(stored["source_availability"]["github"], "observed")
        self.assertNotEqual(stored["source_availability"]["linear"], "observed")
        self.assertNotIn("FIXTURE_ERROR_CANARY", json.dumps(stored))


if __name__ == "__main__":
    unittest.main()
