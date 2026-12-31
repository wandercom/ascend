"""Reject invalid Git settings before init or doctor touches the workspace."""

import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest

from ascend import config
from ascend.audit import log_operation, read_audit
from ascend.cli import main
from ascend.commands import init
from tests.test_cli import _capture_json, isolated_home as isolated_home
from tests.test_init_schema_repair import (
    current_db as current_db, legacy_db as legacy_db,
)


def _assert_config_error(
    capsys: pytest.CaptureFixture[str], argv: list[str], key: str,
) -> None:
    original = config.CONFIG_PATH.read_bytes()
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert len(captured.err.splitlines()) == 1
    assert captured.err.startswith(f"ascend: error: config key {key} ")
    assert config.CONFIG_PATH.read_bytes() == original


def _tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    return {row[0] for row in rows}


def test_init_zero_workers_leaves_only_config(
    isolated_home: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    config.CONFIG_PATH.write_text("git_workers: 0\n")

    _assert_config_error(capsys, ["init"], "git_workers")

    assert list(isolated_home.iterdir()) == [config.CONFIG_PATH]


def test_init_json_fractional_timeout_leaves_audit_unchanged(
    capsys: pytest.CaptureFixture[str],
) -> None:
    log_operation("config show")
    before = read_audit()
    config.CONFIG_PATH.write_text("git_log_timeout_seconds: 1.5\n")

    _assert_config_error(capsys, ["init", "--json"], "git_log_timeout_seconds")

    assert read_audit() == before
    assert not config.DB_PATH.exists()


def test_doctor_invalid_workers_leaves_v3_schema_unchanged(
    legacy_db: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    path = legacy_db.rename(config.DB_PATH)
    config.CONFIG_PATH.write_text("git_workers: many\n")
    # Ascend's own connection helper would migrate the database during inspection.
    columns = "PRAGMA table_info(performance_snapshots)"
    with closing(sqlite3.connect(path)) as conn:
        before = conn.execute(columns).fetchall()

    _assert_config_error(capsys, ["doctor"], "git_workers")

    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT version FROM schema_version").fetchall() == [(3,)]
        assert conn.execute(columns).fetchall() == before
        assert "sync_watermarks" not in _tables(conn)


def test_doctor_json_negative_timeout_stops_before_db_check(
    current_db: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    current_db.rename(config.DB_PATH)
    config.CONFIG_PATH.write_text("git_log_timeout_seconds: -4\n")

    with patch.object(init, "check_db", wraps=init.check_db) as check_db:
        _assert_config_error(capsys, ["doctor", "--json"], "git_log_timeout_seconds")
    check_db.assert_not_called()


def test_init_boolean_workers_leaves_goals_missing(
    current_db: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    path = current_db.rename(config.DB_PATH)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DROP TABLE goals")
    config.CONFIG_PATH.write_text("git_workers: false\n")

    with patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connect:
        _assert_config_error(capsys, ["init"], "git_workers")
    assert path.is_file()
    with closing(sqlite3.connect(path)) as conn:
        assert "goals" not in _tables(conn)
    connect.assert_not_called()


def test_first_init_creates_workspace_with_git_defaults(isolated_home: Path) -> None:
    isolated_home.rmdir()  # The CLI fixture starts with an empty workspace.
    result = _capture_json(["init"])
    assert result == {"status": "initialized", "home": str(isolated_home)}
    assert config.CONFIG_PATH.is_file()
    assert config.DB_PATH.is_file()
    for directory in ("history", "transcripts", "schedules"):
        assert (isolated_home / directory).is_dir()
    cfg = config.load_config()
    assert cfg.git_workers == config.GIT_WORKERS
    assert cfg.git_log_timeout_seconds == config.GIT_LOG_TIMEOUT_SECONDS
    assert [entry["command"] for entry in read_audit()] == ["init"]


def test_doctor_reports_unknown_zone_with_valid_git_settings(
    isolated_home: Path, current_db: Path,
) -> None:
    current_db.rename(config.DB_PATH)
    config.save_config(config.AscendConfig(
        repos_dir=str(isolated_home), timezone="Invalid/Example",
        git_workers=1, git_log_timeout_seconds=1,
        anthropic_api_key_env="", linear_api_key_env="", slack_bot_token_env="",
    ))

    report = _capture_json(["doctor"])
    checks = {item["name"]: item for item in report["checks"]}
    assert checks["Time zone"]["status"] == "invalid"
    assert "Invalid/Example" in checks["Time zone"]["detail"]
    assert checks["Database"]["status"] == "ok"
    assert "watermarks" in report
