"""Independent checks for database schema version handling."""

import sqlite3
from contextlib import closing

import pytest

from ascend.db import SCHEMA_VERSION, check_db, init_db


@pytest.fixture
def tmp_db(tmp_path):
    return tmp_path / "test.db"


def test_check_db_reports_current_version_on_new_database(tmp_db):
    init_db(tmp_db).close()

    result = check_db(tmp_db)
    assert result["ok"] is True
    assert result["version"] == SCHEMA_VERSION


def test_init_db_twice_preserves_schema_and_data(tmp_db):
    with closing(init_db(tmp_db)) as conn:
        conn.execute("INSERT INTO teams (name) VALUES ('Example')")
        conn.commit()
        before = list(conn.iterdump())

    with closing(init_db(tmp_db)) as conn:
        assert list(conn.iterdump()) == before
        assert conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0] == 1

    assert check_db(tmp_db)["version"] == SCHEMA_VERSION


def test_init_db_upgrades_version_one_and_creates_current_tables(tmp_db):
    with closing(sqlite3.connect(tmp_db)) as conn:
        conn.execute("CREATE TABLE schema_version (version INTEGER)")
        conn.execute("INSERT INTO schema_version (version) VALUES (1)")
        conn.commit()

    init_db(tmp_db).close()

    with closing(sqlite3.connect(tmp_db)) as conn:
        row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
        assert row[0] == SCHEMA_VERSION
        history = conn.execute("SELECT version FROM schema_version ORDER BY version")
        assert history.fetchall() == [(1,), (SCHEMA_VERSION,)]

    result = check_db(tmp_db)
    assert result["ok"] is True
    assert result["version"] == SCHEMA_VERSION
    for table in (
        "teams",
        "members",
        "member_flags",
        "team_members",
        "meetings",
        "meeting_items",
        "goals",
        "performance_snapshots",
        "sync_watermarks",
        "coaching_entries",
        "schedules",
        "flags",
        "investigations",
        "consequential_actions",
    ):
        assert result["tables"][table] == 0


def test_init_db_preserves_newer_schema_version(tmp_db):
    newer = SCHEMA_VERSION + 1
    with closing(init_db(tmp_db)) as conn:
        conn.execute("INSERT INTO schema_version (version) VALUES (?)", (newer,))
        conn.commit()
        before = list(conn.iterdump())

    with closing(init_db(tmp_db)) as conn:
        assert list(conn.iterdump()) == before

    assert check_db(tmp_db)["version"] == newer
