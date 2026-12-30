"""Daily ratios must depend on authored lines across all committed rows."""

import json
import random
import unittest
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from ascend.db import get_connection, init_db
from ascend.snapshot_days import all_days, member_days


def insert(conn, member, day, metrics):
    conn.execute(
        """INSERT INTO performance_snapshots (member_id, date, source, metrics, score)
           VALUES (?, ?, 'manual', ?, 0)""",
        (member, day, json.dumps(metrics)),
    )


def database(path):
    with closing(init_db(path)) as conn, conn:
        conn.executemany("INSERT INTO members (id, name) VALUES (?, ?)",
                         [(1, "Sample A"), (2, "Sample B")])


class DailySnapshotRatios(unittest.TestCase):
    def test_two_manual_writes(self):
        day = "2026-01-11"
        metrics = {"prod_lines_added": 3, "test_lines_added": 1}
        with TemporaryDirectory() as root:
            path = Path(root) / "daily.db"
            database(path)
            for count in (1, 2):
                with closing(get_connection(path)) as conn, conn:
                    insert(conn, 1, day, metrics)
                with closing(get_connection(path)) as conn:
                    row, = member_days(conn, 1, day, day)
                    expected = metrics if count == 1 else {
                        "prod_lines_added": 6, "test_lines_added": 2, "test_ratio": 0.25,
                    }
                    self.assertEqual(row["metrics"], expected)

    def test_null_line_counts(self):
        day = "2026-01-11"
        with TemporaryDirectory() as root:
            path = Path(root) / "daily.db"
            database(path)
            for metrics, expected in [
                ({"prod_lines_added": 3}, {"prod_lines_added": 3}),
                ({"test_lines_added": None},
                 {"prod_lines_added": 3, "test_lines_added": None, "test_ratio": 0.0}),
                ({"prod_lines_added": None, "test_lines_added": 1, "test_ratio": 0.9},
                 {"prod_lines_added": 3, "test_lines_added": 1, "test_ratio": 0.25}),
            ]:
                with closing(get_connection(path)) as conn, conn:
                    insert(conn, 1, day, metrics)
                with closing(get_connection(path)) as conn:
                    row, = member_days(conn, 1, day, day)
                    self.assertEqual(row["metrics"], expected)

    def test_weekly_revisions(self):
        for seed in range(10):
            with self.subTest(seed=seed), TemporaryDirectory() as root:
                self.exercise_week(Path(root) / "weekly.db", random.Random(seed))

    def exercise_week(self, path, rng):
        database(path)
        sunday = date(2026, 1, 11)
        days = [(sunday + timedelta(days=i)).isoformat() for i in range(7)]
        committed = {}
        for revision in (False, True):
            fixture = []
            for member in (1, 2):
                for i, day in enumerate(days):
                    metrics = {
                        "prod_lines_added": rng.randrange(20) if i != 2 else 0,
                        "test_lines_added": rng.randrange(10) if i != 2 else 0,
                    }
                    if i in (3, 4) or (revision and i == 1):
                        metrics["test_ratio"] = 0.875  # deliberately stale
                    fixture.append((member, day, metrics))
            rng.shuffle(fixture)
            if revision:
                with closing(get_connection(path)) as conn:
                    insert(conn, *fixture[0])
                    # Closing mid-transaction discards this partial revision.
                self.check_days(path, days, committed)
            for member, day, metrics in fixture + [fixture[0]]:
                with closing(get_connection(path)) as conn, conn:
                    insert(conn, member, day, metrics)
                committed.setdefault((member, day), []).append(metrics)
                self.check_days(path, days, committed)

    def check_days(self, path, days, committed):
        with closing(get_connection(path)) as conn:
            rows = all_days(conn, days[0], days[-1])
        self.assertEqual(len(rows), len(committed))
        actual = {(row["member_id"], row["date"]): row["metrics"] for row in rows}
        self.assertEqual(actual.keys(), committed.keys())
        for key, entries in committed.items():
            if len(entries) == 1:
                self.assertEqual(actual[key], entries[0], key)
                continue
            prod = sum(entry["prod_lines_added"] for entry in entries)
            tests = sum(entry["test_lines_added"] for entry in entries)
            ratio = round(tests / (prod + tests), 3) if prod + tests else 0.0
            self.assertEqual(actual[key], {
                "prod_lines_added": prod, "test_lines_added": tests, "test_ratio": ratio,
            }, key)
