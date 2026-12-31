"""Exercise explicit initialization of partially upgraded SQLite workspaces."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from ascend.db import get_connection, init_db

APPLIED_AT = "2026-11-01 00:00:00"
# SQLite's datetime('now') never produces a trailing Z, even in the same second.
MEETING_CREATED_AT = "2026-11-03T12:00:00Z"


@pytest.fixture
def current_db(tmp_path: Path) -> Path:
    path = tmp_path / "test.db"
    with closing(init_db(path)) as conn, conn:
        conn.execute("INSERT INTO members (id, name) VALUES (17, 'Test Member')")
        conn.execute("UPDATE schema_version SET applied_at = ?", (APPLIED_AT,))
    return path


@pytest.fixture
def legacy_db(current_db: Path) -> Path:
    # Use plain SQLite so first-use migration only runs when the test opens Ascend.
    with closing(sqlite3.connect(current_db)) as conn, conn:
        conn.execute("DROP TABLE sync_watermarks")
        conn.execute("ALTER TABLE performance_snapshots DROP COLUMN window_start")
        conn.execute("ALTER TABLE performance_snapshots DROP COLUMN window_end")
        conn.execute("UPDATE schema_version SET version = 3")
    return current_db


def _assert_upgrade_history(conn: sqlite3.Connection) -> None:
    history = conn.execute(
        "SELECT version, applied_at FROM schema_version ORDER BY rowid"
    ).fetchall()
    assert [row[0] for row in history] == [3, 4]
    assert history[0][1] == APPLIED_AT


def test_init_restores_goals_and_preserves_snapshot(legacy_db: Path) -> None:
    snapshot = (
        41,
        17,
        "2026-11-02",
        "github",
        '{ "prs_merged" : 3 }',
        8.5,
        "2026-11-02 12:00:00",
    )
    with closing(sqlite3.connect(legacy_db)) as conn, conn:
        conn.execute("DROP TABLE goals")
        conn.execute(
            "INSERT INTO performance_snapshots "
            "(id, member_id, date, source, metrics, score, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            snapshot,
        )

    with closing(init_db(legacy_db)) as conn, conn:
        conn.execute(
            "INSERT INTO goals (member_id, team_id, cycle, type, title, description, "
            "target_value, status) VALUES (?, ?, ?, ?, ?, ?, ?, 'active')",
            (17, None, "2026-Q4", "objective", "Write a guide", "Cover setup", 1),
        )

    with closing(sqlite3.connect(legacy_db)) as conn:
        assert conn.execute(
            "SELECT member_id, type, title, current_value, status FROM goals"
        ).fetchall() == [(17, "objective", "Write a guide", 0, "active")]
        assert conn.execute(
            "SELECT id, member_id, date, source, metrics, score, created_at, "
            "window_start, window_end FROM performance_snapshots"
        ).fetchall() == [snapshot + (None, None)]
        _assert_upgrade_history(conn)


def test_init_restores_schedules_after_get_connection(legacy_db: Path) -> None:
    with closing(sqlite3.connect(legacy_db)) as conn, conn:
        conn.execute("DROP TABLE schedules")

    get_connection(legacy_db).close()
    init_db(legacy_db).close()

    with closing(sqlite3.connect(legacy_db)) as conn:
        tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        assert "schedules" in {row[0] for row in tables}
        _assert_upgrade_history(conn)


def test_repeated_init_restores_coaching_entries(current_db: Path) -> None:
    with closing(sqlite3.connect(current_db)) as conn, conn:
        conn.execute("DROP TABLE coaching_entries")

    init_db(current_db).close()
    with closing(init_db(current_db)) as conn, conn:
        conn.execute(
            "INSERT INTO coaching_entries (member_id, kind, content) "
            "VALUES (17, 'observation', 'Shared a draft')"
        )

    with closing(sqlite3.connect(current_db)) as conn:
        assert conn.execute(
            "SELECT member_id, kind, content FROM coaching_entries"
        ).fetchall() == [(17, "observation", "Shared a draft")]
        history = conn.execute("SELECT version, applied_at FROM schema_version")
        assert history.fetchall() == [(4, APPLIED_AT)]


def _insert_meeting(
    conn: sqlite3.Connection,
    meeting_id: int,
    raw_text: str,
    summary: str | None = None,
    *,
    created_at: str = MEETING_CREATED_AT,
) -> None:
    conn.execute(
        "INSERT INTO meetings (id, member_id, date, raw_text, summary, created_at) "
        "VALUES (?, 17, '2026-11-03', ?, ?, ?)",
        (meeting_id, raw_text, summary, created_at),
    )


def _matches(conn: sqlite3.Connection, term: str) -> list[int]:
    rows = conn.execute(
        "SELECT rowid FROM meetings_fts WHERE meetings_fts MATCH ?", (term,)
    )
    return [row[0] for row in rows]


def test_init_indexes_existing_meetings_when_fts_is_missing(current_db: Path) -> None:
    meetings = "SELECT * FROM meetings ORDER BY id"
    with closing(sqlite3.connect(current_db)) as conn, conn:
        _insert_meeting(
            conn,
            22,
            "Review the samples",
            summary="Start with amber",
            created_at="2026-11-03T09:00:00Z",
        )
        _insert_meeting(conn, 23, "Discuss the moonstone sample")
        original = conn.execute(meetings).fetchall()
        conn.execute("DROP TABLE meetings_fts")

    init_db(current_db).close()

    with closing(sqlite3.connect(current_db)) as conn:
        assert _matches(conn, "moonstone") == [23]
        assert _matches(conn, "amber") == [22]
        assert conn.execute(meetings).fetchall() == original


def test_repeated_init_preserves_meeting_created_at(current_db: Path) -> None:
    with closing(sqlite3.connect(current_db)) as conn, conn:
        _insert_meeting(conn, 23, "Discuss the moonstone sample")
        conn.execute("DROP TABLE meetings_fts")

    init_db(current_db).close()
    init_db(current_db).close()

    with closing(sqlite3.connect(current_db)) as conn:
        assert _matches(conn, "moonstone") == [23]
        row = conn.execute("SELECT created_at FROM meetings WHERE id = 23").fetchone()
        assert row == (MEETING_CREATED_AT,)


def test_init_restores_meeting_insert_trigger(current_db: Path) -> None:
    with closing(sqlite3.connect(current_db)) as conn, conn:
        conn.execute("DROP TRIGGER meetings_ai")

    init_db(current_db).close()

    with closing(sqlite3.connect(current_db)) as conn, conn:
        _insert_meeting(conn, 24, "Discuss the riverstone sample")
        assert _matches(conn, "riverstone") == [24]


def test_init_restores_meeting_update_trigger(current_db: Path) -> None:
    with closing(sqlite3.connect(current_db)) as conn, conn:
        _insert_meeting(conn, 25, "copperleaf")
        conn.execute("DROP TRIGGER meetings_au")

    init_db(current_db).close()

    with closing(sqlite3.connect(current_db)) as conn, conn:
        assert _matches(conn, "copperleaf") == [25]
        conn.execute("UPDATE meetings SET raw_text = 'silverleaf' WHERE id = 25")
        assert _matches(conn, "silverleaf") == [25]
        assert _matches(conn, "copperleaf") == []


def test_init_restores_meeting_delete_trigger(current_db: Path) -> None:
    with closing(sqlite3.connect(current_db)) as conn, conn:
        _insert_meeting(conn, 26, "sandstone")
        conn.execute("DROP TRIGGER meetings_ad")

    init_db(current_db).close()

    with closing(sqlite3.connect(current_db)) as conn, conn:
        assert _matches(conn, "sandstone") == [26]
        conn.execute("DELETE FROM meetings WHERE id = 26")
        assert _matches(conn, "sandstone") == []
