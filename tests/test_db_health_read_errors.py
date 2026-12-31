"""Connection cleanup and SQLite read failures during database health checks."""

import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ascend.db import SCHEMA_VERSION, check_db
from tests.src_ascend_db.contract_test import (
    empty_db as empty_db,
    initialized_db as initialized_db,
)


@contextmanager
def _expect_closed_connection(
    path: Path, factory: type[sqlite3.Connection] = sqlite3.Connection,
) -> Iterator[None]:
    with closing(sqlite3.connect(path, factory=factory)) as conn:
        with patch.object(sqlite3, "connect", return_value=conn):
            yield
        # Probe the retained handle before the test's own cleanup can close it.
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")


def test_check_db_closes_empty_database(empty_db: Path) -> None:
    with _expect_closed_connection(empty_db):
        result = check_db(empty_db)
        assert result == {"ok": False, "error": "Schema not initialized"}


def test_check_db_closes_on_missing_version_column(empty_db: Path) -> None:
    with closing(sqlite3.connect(empty_db)) as conn, conn:
        conn.execute("CREATE TABLE schema_version (revision INTEGER)")

    with _expect_closed_connection(empty_db):
        result = check_db(empty_db)
        assert result == {"ok": False, "error": "Schema not initialized"}


def _assert_read_error(path: Path, table: str, error: sqlite3.Error) -> None:
    query = rf"\bfrom\s+(?:main\.)?\W*{table}\b"
    if table != "schema_version":
        # Only fail the count, even if the check first probes for the table.
        query = rf"\bcount\s*\(.*?{query}"

    class FailingConnection(sqlite3.Connection):
        def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
            # Let SQLite resolve the table before injecting the read failure.
            cursor = super().execute(sql, parameters)
            if re.search(query, sql, re.I | re.S):
                raise error
            return cursor

    with _expect_closed_connection(path, FailingConnection):
        with pytest.raises(type(error)) as raised:
            check_db(path)
        assert raised.value is error


def test_check_db_closes_on_schema_read_corruption(initialized_db: Path) -> None:
    error = sqlite3.DatabaseError("database disk image is malformed")
    _assert_read_error(initialized_db, "schema_version", error)


def test_check_db_propagates_members_disk_io_error(initialized_db: Path) -> None:
    error = sqlite3.OperationalError("disk I/O error")
    _assert_read_error(initialized_db, "members", error)


def test_check_db_propagates_meetings_operational_error(initialized_db: Path) -> None:
    error = sqlite3.OperationalError("interrupted")
    _assert_read_error(initialized_db, "meetings", error)


def test_check_db_propagates_goals_corruption(initialized_db: Path) -> None:
    error = sqlite3.DatabaseError("database disk image is malformed")
    _assert_read_error(initialized_db, "goals", error)


def test_check_db_reports_missing_table_and_closes(initialized_db: Path) -> None:
    with closing(sqlite3.connect(initialized_db)) as conn, conn:
        conn.execute("DROP TABLE goals")

    with _expect_closed_connection(initialized_db):
        result = check_db(initialized_db)
    assert result["ok"] is True
    assert result["version"] == SCHEMA_VERSION
    assert result["tables"]["goals"] is None
    assert result["tables"]["schedules"] == 0
    assert result["schema_drift"] == {
        "expected_version": SCHEMA_VERSION,
        "missing_tables": ["goals"],
        "fix": "run `ascend init` to apply pending migrations",
    }


def test_check_db_closes_healthy_database(initialized_db: Path) -> None:
    with _expect_closed_connection(initialized_db):
        result = check_db(initialized_db)
    assert result["ok"] is True
    assert result["tables"]["members"] == 0
    assert "schema_drift" not in result
