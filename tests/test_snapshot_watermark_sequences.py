"""Exercise committed snapshot chronology across independent SQLite writers."""

import random
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ascend.sync_state import advance_watermark, get_watermark, migrate

START = datetime(2032, 4, 2, tzinfo=timezone.utc)
DAY = timedelta(days=1)
SOURCE = "snapshots"


def initialize(path: Path) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE performance_snapshots (id INTEGER PRIMARY KEY)")
        migrate(conn)
        assert get_watermark(conn, SOURCE) is None


def persisted(path: Path) -> datetime | None:
    with closing(sqlite3.connect(path)) as reader:
        return get_watermark(reader, SOURCE)


def overlap(path: Path, older: datetime, newer: datetime) -> None:
    with closing(sqlite3.connect(path)) as first, closing(sqlite3.connect(path)) as second:
        # SQLite traces BEGIN before the first writer acquires the write lock.
        # Record results outside the callback because sqlite3 swallows its exceptions.
        committed = []

        def compete(statement: str) -> None:
            if statement.strip().upper() == "BEGIN":
                changed = advance_watermark(second, SOURCE, newer)
                second.commit()
                committed.append(changed)

        first.set_trace_callback(compete)
        changed = advance_watermark(first, SOURCE, older)
        first.commit()

    assert committed == [True]
    assert (persisted(path), changed) == (newer, False)


def test_older_writer_resumes_after_newer_commit(tmp_path: Path) -> None:
    path = tmp_path / "snapshots.db"
    initialize(path)
    overlap(path, START, START + DAY)


@pytest.mark.parametrize("seed", range(10))
def test_snapshot_sequences(tmp_path: Path, seed: int) -> None:
    path = tmp_path / "snapshots.db"
    initialize(path)
    rng = random.Random(seed)
    expected = None
    actions = ["advance", "repeat", "older", "rollback", "overlap"] * 10
    rng.shuffle(actions)
    # Start with a committed value so repeats and older attempts are meaningful.
    index = actions.index("advance")
    actions[0], actions[index] = actions[index], actions[0]

    for step, action in enumerate(actions):
        previous = expected
        delta = rng.randint(1, 5) * DAY
        candidate = START if previous is None else previous + delta
        if action == "overlap":
            expected = candidate + DAY
            overlap(path, candidate, expected)
        else:
            if action == "repeat":
                candidate = previous
            elif action == "older":
                candidate = previous - delta
            with closing(sqlite3.connect(path)) as writer:
                changed = advance_watermark(writer, SOURCE, candidate)
                assert changed is (action in ("advance", "rollback")), (step, action)
                if action == "rollback":
                    writer.rollback()
                else:
                    writer.commit()
                    if changed:
                        expected = candidate

        actual = persisted(path)
        assert actual == expected, (step, action)
        assert previous is None or actual >= previous, (step, action)
