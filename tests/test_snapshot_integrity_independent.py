"""Offline snapshot checks with fabricated activity and a temporary roster."""

from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ascend.integrations import snapshot
from tests import test_performance_availability_independent as fixtures


# Use the report's source identifiers for both the collectors and the stored markers.
keys = fixtures.isolated_functions(
    fixtures.ROOT / "commands/report.py", {"_PERFORMANCE_SOURCE_KEYS"}, {},
)["_PERFORMANCE_SOURCE_KEYS"]
REPOS = next(source for source, metrics in keys.items() if "commits_count" in metrics)
ISSUES = next(source for source, metrics in keys.items() if "issues_completed" in metrics)


class IssueBatch(list):
    def __init__(self, *states, complete=True):
        super().__init__({"state": {"name": state}} for state in states)
        self.coverage_complete = complete


class SnapshotIntegrityTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.path = root / "snapshot.db"
        self.conn = self.enterContext(closing(sqlite3.connect(self.path)))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("CREATE TABLE performance_snapshots "
                          "(id INTEGER PRIMARY KEY, member_id, date, source, metrics, score)")
        self.config = SimpleNamespace(repos_dir=root, **{
            f"{REPOS}_org": "fixture", f"{ISSUES}_api_key_env": "FIXTURE_ONLY",
        })
        self.repos = SimpleNamespace(compute_flow_metrics=lambda _: {})
        self.issues = SimpleNamespace(
            get_effective_team_ids=lambda _: ["team-1"],
            fetch_member_issues=Mock(return_value=IssueBatch()),
            count_reopened=lambda *_: 0,
            bug_share=lambda _: 0.0,
        )
        self.enterContext(patch.dict(sys.modules, {
            f"ascend.integrations.{REPOS}": self.repos,
            f"ascend.integrations.{ISSUES}": self.issues,
            "ascend.integrations.codestats": SimpleNamespace(test_ratio=lambda _: 0.0),
        }))
        self.enterContext(patch.object(snapshot, "os", SimpleNamespace(
            environ={"FIXTURE_ONLY": "fixture"},
        )))

    def take(self, activity=None, **options):
        if activity is None:
            activity = fixtures.TestFabricatedAvailability.empty()
        return snapshot.take_snapshot(
            1, "member-1", "handle-1", self.conn, self.config,
            gh_data_all={"handle-1": activity}, **options,
        )

    def stored_coverage(self, activity=None):
        self.assertEqual(self.take(activity)["errors"], [])
        row = self.conn.execute(
            "SELECT metrics FROM performance_snapshots ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return json.loads(row["metrics"])["source_availability"]

    def test_incomplete_repository_coverage(self):
        activity = fixtures.TestFabricatedAvailability.empty()
        self.assertEqual(self.stored_coverage(activity)[REPOS], "observed")
        activity["coverage_complete"] = False
        self.assertNotEqual(self.stored_coverage(activity)[REPOS], "observed")

    def test_every_team_must_be_complete(self):
        self.issues.get_effective_team_ids = lambda _: ["team-1", "team-2"]
        self.assertEqual(self.stored_coverage()[ISSUES], "observed")
        self.issues.fetch_member_issues.side_effect = [IssueBatch(), IssueBatch(complete=False)]
        self.assertEqual(self.stored_coverage()[ISSUES], "unavailable")

        self.issues.fetch_member_issues.side_effect = [IssueBatch(complete=False), IssueBatch()]
        self.assertEqual(self.stored_coverage()[ISSUES], "unavailable")

    def test_completed_issues_are_separate(self):
        self.issues.fetch_member_issues.return_value = IssueBatch("Done", "Completed", "In Progress")
        metrics = self.take()["metrics"]
        self.assertEqual((metrics["issues_completed"], metrics["issues_in_progress"]), (2, 1))

    def test_collection_errors_reach_caller(self):
        result = self.take({"error": "fixture read failed"})
        self.assertIn("fixture read failed", " ".join(result["errors"]))

    def test_historical_day_is_committed(self):
        self.take(date_str="2001-02-03")
        with closing(sqlite3.connect(self.path)) as reader:
            rows = reader.execute("SELECT member_id, date FROM performance_snapshots").fetchall()
        self.assertEqual(rows, [(1, "2001-02-03")])

    def test_historical_day_preserves_existing_rows(self):
        existing = [
            (1, 1, "2001-02-02", "sync", '{"commits_count": 3}', 3),
            (2, 1, "2001-02-03", "sync", '{"commits_count": 4}', 4),
        ]
        self.conn.executemany("INSERT INTO performance_snapshots VALUES (?, ?, ?, ?, ?, ?)",
                              existing)
        self.conn.commit()
        self.take(date_str="2001-02-03")
        with closing(sqlite3.connect(self.path)) as reader:
            rows = reader.execute("SELECT * FROM performance_snapshots ORDER BY id").fetchall()
        self.assertEqual(rows[:-1], existing)
        self.assertEqual(rows[-1][1:3], (1, "2001-02-03"))

    def test_failed_batch_recovers_every_active_member(self):
        self.conn.execute(f"CREATE TABLE members (id, name, {REPOS}, email, personal_email, status)")
        self.conn.executemany(
            "INSERT INTO members VALUES (?, ?, ?, NULL, NULL, ?)",
            [(1, "member-1", "handle-1", "active"),
             (2, "member-2", "handle-2", "inactive"),
             (3, "member-3", "handle-3", "active"),
             (4, "member-4", None, "active")],
        )
        batch = Mock(side_effect=RuntimeError("batch failed"))

        def individual(handle, *args, **kwargs):
            count = {"handle-1": 1, "handle-2": 4, "handle-3": 2}[handle]
            return dict(fixtures.TestFabricatedAvailability.empty(), commits=[{}] * count)

        setattr(self.repos, f"fetch_all_{REPOS}", batch)
        setattr(self.repos, f"fetch_member_{REPOS}", individual)
        results = snapshot.take_all_snapshots(self.conn, self.config)
        batch.assert_called_once()
        self.assertCountEqual([member[REPOS] for member in batch.call_args.args[0]],
                              ["handle-1", "handle-3"])
        self.assertCountEqual(
            [(row["member_id"], row["metrics"]["commits_count"]) for row in results],
            [(1, 1), (3, 2), (4, 0)],
        )


if __name__ == "__main__":
    unittest.main()
