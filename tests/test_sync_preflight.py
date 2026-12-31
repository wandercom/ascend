"""Invalid sync windows must leave new and version 3 workspaces untouched."""

import sqlite3
from contextlib import closing, redirect_stderr
from io import StringIO
from pathlib import Path

import pytest

from ascend import clock
from ascend.cli import main
from ascend.db import init_db
from tests.sync_watermark_support import utc
from tests.test_integrations import _capture_json
from tests.test_integrations import isolated_home as isolated_home


@pytest.fixture
def db_path(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    now = utc("2026-08-04T12:00:00Z")
    monkeypatch.setattr(clock, "now", lambda: now)
    return isolated_home / "ascend.db"


@pytest.fixture
def legacy_db_uri(db_path: Path) -> str:
    """Restore the schema that predates windowed sync."""
    with closing(init_db(db_path)) as conn, conn:
        conn.execute("DROP TABLE sync_watermarks")
        conn.execute("ALTER TABLE performance_snapshots DROP COLUMN window_start")
        conn.execute("ALTER TABLE performance_snapshots DROP COLUMN window_end")
        conn.execute("UPDATE schema_version SET version = 3")
    # Inspect read-only so the check cannot create or migrate the database.
    return f"{db_path.as_uri()}?mode=ro"


def assert_usage_error(*args: str) -> None:
    stderr = StringIO()
    with redirect_stderr(stderr), pytest.raises(SystemExit) as exc:
        main(["sync", *args])
    assert exc.value.code == 2
    message = stderr.getvalue()
    assert len(message.splitlines()) == 1
    for option in ("--since", "--hours"):
        if option in args:
            assert option in message


def test_bad_since_does_not_create_database(db_path: Path) -> None:
    assert not any(db_path.parent.iterdir())
    assert_usage_error("--since", "bad-date")
    assert not db_path.exists()


def test_github_conflicting_options_do_not_create_database(db_path: Path) -> None:
    assert_usage_error("github", "--since", "2026-08-01", "--hours", "6")
    assert not db_path.exists()


def test_slack_future_since_does_not_create_database(db_path: Path) -> None:
    (db_path.parent / "config.yaml").write_text("timezone: America/Chicago\n")
    assert_usage_error("slack", "--since", "2026-08-05")
    assert not db_path.exists()


def test_slack_accepts_since_when_the_workspace_day_has_started(db_path: Path) -> None:
    # At noon UTC it is already 02:00 on August 5 in Kiritimati.
    (db_path.parent / "config.yaml").write_text(
        "timezone: Pacific/Kiritimati\nslack_bot_token_env: TEST_UNUSED_KEY\n"
    )
    init_db(db_path).close()
    result = _capture_json(["sync", "slack", "--since", "2026-08-05"])
    window = result["source"]["window"]
    assert utc(window["since"]) == utc("2026-08-04T10:00:00Z")
    assert utc(window["until"]) == clock.now()


def test_snapshot_invalid_date_does_not_migrate_snapshots(legacy_db_uri: str) -> None:
    assert_usage_error("snapshot", "--since", "2026-02-30")

    with closing(sqlite3.connect(legacy_db_uri, uri=True)) as conn:
        version = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
        columns = {row[1] for row in conn.execute("PRAGMA table_info(performance_snapshots)")}
    assert version == 3
    assert "window_start" not in columns
    assert "window_end" not in columns


def test_linear_zero_hours_does_not_create_watermarks(legacy_db_uri: str) -> None:
    assert_usage_error("linear", "--hours", "0")

    with closing(sqlite3.connect(legacy_db_uri, uri=True)) as conn:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sync_watermarks'"
        ).fetchone()
    assert row is None
