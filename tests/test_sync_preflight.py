"""Validate sync windows before creating, upgrading or opening the workspace database."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from ascend import clock, config
from ascend.cli import main
from ascend.commands import sync_sources
from ascend.integrations.github_window import GithubRead
from tests.test_init_schema_repair import (
    _assert_upgrade_history, current_db as current_db, legacy_db as legacy_db,
)
from tests.test_integrations import _capture_json, isolated_home as isolated_home
from tests.test_workspace_git_preflight import _tables

from .sync_watermark_support import HOUR, START, source


@pytest.fixture(autouse=True)
def offline_github(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_sources, "github_read", lambda run, window: GithubRead(window=window))


def _assert_usage_error(
    capsys: pytest.CaptureFixture[str], argv: list[str], message: str,
) -> None:
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"ascend: error: {message}\n"


def test_sync_bad_since_leaves_empty_workspace(
    isolated_home: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    assert list(isolated_home.iterdir()) == []

    _assert_usage_error(
        capsys, ["sync", "--since", "bad-date"],
        "cannot read --since 'bad-date': use YYYY-MM-DD or an ISO date-time",
    )

    assert not config.DB_PATH.exists()


def test_github_conflicting_options_do_not_create_db(capsys: pytest.CaptureFixture[str]) -> None:
    _assert_usage_error(
        capsys, ["sync", "github", "--since", "2026-08-01", "--hours", "6"],
        "--since and --hours cannot be used together",
    )

    assert not config.DB_PATH.exists()


def test_slack_future_date_does_not_create_db(capsys: pytest.CaptureFixture[str]) -> None:
    config.CONFIG_PATH.write_text("timezone: UTC\n")
    instant = datetime(2026, 8, 4, 12, tzinfo=UTC)

    with patch.object(clock, "now", return_value=instant) as now:
        _assert_usage_error(
            capsys, ["sync", "slack", "--since", "2026-08-05"],
            f"--since '2026-08-05' is after the run start ({instant.isoformat()})",
        )

    now.assert_called_once_with()
    assert not config.DB_PATH.exists()


def test_snapshot_invalid_date_leaves_v3_columns_unchanged(
    legacy_db: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    path = legacy_db.rename(config.DB_PATH)

    _assert_usage_error(
        capsys, ["sync", "snapshot", "--since", "2026-02-30"],
        "cannot read --since '2026-02-30': use YYYY-MM-DD or an ISO date-time",
    )

    with closing(sqlite3.connect(path)) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(performance_snapshots)")}
        assert columns
        assert "window_start" not in columns
        assert "window_end" not in columns
        assert conn.execute("SELECT version FROM schema_version").fetchall() == [(3,)]


def test_linear_zero_hours_does_not_add_watermarks_to_v3(
    legacy_db: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    path = legacy_db.rename(config.DB_PATH)

    _assert_usage_error(
        capsys, ["sync", "linear", "--hours", "0"],
        "--hours must be a positive number of hours",
    )

    with closing(sqlite3.connect(path)) as conn:
        assert "sync_watermarks" not in _tables(conn)
        assert conn.execute("SELECT version FROM schema_version").fetchall() == [(3,)]


def test_sync_before_chicago_midnight_does_not_open_v4(
    current_db: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    current_db.rename(config.DB_PATH)
    config.CONFIG_PATH.write_text("timezone: America/Chicago\n")
    # December 4 starts at 06:00 UTC in Chicago.
    instant = datetime(2026, 12, 4, 5, 30, tzinfo=UTC)

    with (
        patch.object(clock, "now", return_value=instant) as now,
        patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connect,
    ):
        _assert_usage_error(
            capsys, ["sync", "--since", "2026-12-04"],
            f"--since '2026-12-04' is after the run start ({instant.isoformat()})",
        )
    now.assert_called_once_with()
    connect.assert_not_called()


def test_sync_unknown_timezone_does_not_create_db(capsys: pytest.CaptureFixture[str]) -> None:
    config.CONFIG_PATH.write_text("timezone: Invalid/Nowhere\n")

    _assert_usage_error(
        capsys, ["sync"],
        "configured time zone 'Invalid/Nowhere' is not a known IANA zone; fix it with "
        "`ascend config set timezone NAME`",
    )

    assert not config.DB_PATH.exists()


def test_valid_sync_upgrades_v3_and_uses_one_run_start(legacy_db: Path) -> None:
    path = legacy_db.rename(config.DB_PATH)
    config.save_config(config.AscendConfig(
        timezone="America/Chicago", linear_api_key_env="", slack_bot_token_env="",
    ))
    midnight = START - 12 * HOUR

    with patch.object(clock, "now", return_value=START) as now:
        result = _capture_json(["sync", "--since", "2026-12-04"])

    now.assert_called_once_with()
    for name in ("github", "snapshots"):
        source(result["sources"][name], "complete", midnight, START, START, True)
    for name in ("linear", "slack"):
        source(result["sources"][name], "not_configured", midnight, START, None, False)
    with closing(sqlite3.connect(path)) as conn:
        _assert_upgrade_history(conn)
        assert conn.execute(
            "SELECT window_start, window_end FROM performance_snapshots"
        ).fetchall() == [(midnight.isoformat(), START.isoformat())]
