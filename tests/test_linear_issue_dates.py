"""Only readable Linear issue dates can advance sync or publish snapshots."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from ascend import clock, config
from ascend.cli import main
from ascend.commands import sync_sources
from ascend.db import init_db
from ascend.integrations import linear
from ascend.integrations.github_window import GithubRead
from ascend.integrations.linear_window import LinearRead, read_linear, slice_metrics
from ascend.sync_state import advance_watermark, get_watermark
from ascend.sync_windows import Window
from tests.test_linear_window import page
from tests.test_reports import _capture_json, isolated_home as isolated_home
from tests.test_sync_watermark_backfill import rows
from tests.test_sync_watermark_daily import issue

from .sync_watermark_support import DAY, HOUR, source

START = datetime(2030, 3, 1, 8, tzinfo=UTC)
UPDATED = START + 2 * HOUR
NOON = START + 4 * HOUR
SOURCES = ("linear", "snapshots")


def fern_issue(number: int, state: str = "Done", **dates: object) -> dict:
    return dict(issue(number, UPDATED, state, "task"), identifier=f"FN-{number}", **dates)


@contextmanager
def serve(*issues: dict) -> Iterator[None]:
    """Return a complete issue page and an empty, complete reopen history."""

    def graphql(api_key: str, query: str, variables: dict, **options: int) -> dict:
        return page([] if "assignee" in variables else list(issues))

    with patch.object(linear, "_graphql", graphql):
        yield


def read(*issues: dict) -> LinearRead:
    with serve(*issues):
        return read_linear("fixture", ["Fern"], [], START)


def assert_reason(reason: str | None, identifier: str, field: str) -> None:
    assert reason and "Fern" in reason
    assert identifier in reason
    assert field in reason


def test_unreadable_update_fails_a_complete_page() -> None:
    bad = fern_issue(11, updatedAt="yesterday-ish")
    result = read(fern_issue(10, "In Progress"), bad)
    assert result.status == "failed"
    assert_reason(result.reason, "FN-11", "updatedAt")


def test_impossible_completion_date_cannot_fall_back_to_update(conn: sqlite3.Connection) -> None:
    bad = fern_issue(12, updatedAt="2030-03-01T10:00:00Z", completedAt="2030-02-30T09:00:00Z")
    result = read(bad)
    assert result.status == "failed"
    assert_reason(result.reason, "FN-12", "completedAt")
    failed_sync(conn, bad, "completedAt", NOON)


def test_numeric_update_fails_the_read() -> None:
    result = read(fern_issue(16, "In Progress", updatedAt=42))
    assert result.status == "failed"
    assert_reason(result.reason, "FN-16", "updatedAt")


def test_blank_completion_is_not_a_missing_completion() -> None:
    result = read(fern_issue(17, completedAt=""))
    assert result.status == "failed"
    assert_reason(result.reason, "FN-17", "completedAt")


@pytest.mark.parametrize("date", [
    "2030-03-01", " 20300301 ", "2030-W09-5",
    "2030-03-01Z", "2030-03-01+05:30", "2030-03-01-05:00", "2030-W09-0500",
    "2030-03-01\u221205:00",
])
def test_date_only_update_fails_the_read(date: str) -> None:
    result = read(fern_issue(19, "In Progress", updatedAt=date))
    assert result.status == "failed"
    assert_reason(result.reason, "FN-19", "updatedAt")


@pytest.mark.parametrize("midnight", [
    "2030-03-01T00:00:00Z", "2030-03-01 00:00:00", "20300301t000000",
    "2030-02-28T19:00:00-05:00", " 2030-W09-5T00:00:00.000+00:00 ", "2030-03-01-00:00:00Z",
])
def test_explicit_midnight_counts_before_the_window_start(midnight: str) -> None:
    result = read(fern_issue(20, completedAt=midnight))
    assert result.status == "complete"
    before = Window(since=START.replace(hour=0), until=START)
    after = Window(since=START, until=NOON)
    assert slice_metrics(result, "quillbot", before)["issues_completed"] == 1
    assert slice_metrics(result, "quillbot", after)["issues_completed"] == 0


@pytest.mark.parametrize("present", [False, True], ids=["absent", "null"])
def test_legacy_completion_uses_the_update_time(present: bool) -> None:
    legacy = fern_issue(18, completedAt=None)
    if not present:
        del legacy["completedAt"]
    result = read(legacy)
    assert result.status == "complete"
    before = Window(since=START, until=UPDATED)
    after = Window(since=UPDATED, until=NOON)
    assert slice_metrics(result, "quillbot", before)["issues_completed"] == 0
    assert slice_metrics(result, "quillbot", after)["issues_completed"] == 1


@pytest.fixture
def conn(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[sqlite3.Connection]:
    settings = config.AscendConfig(
        timezone="UTC", linear_team_ids=["Fern"], linear_api_key_env="ASCEND_TEST_LINEAR",
        slack_bot_token_env="ASCEND_TEST_SLACK",
    )
    config.save_config(settings)
    monkeypatch.setenv(settings.linear_api_key_env, "fixture")
    monkeypatch.setattr(sync_sources, "github_read", lambda run, window: GithubRead(window=window))
    with closing(init_db(isolated_home / "ascend.db")) as db:
        db.execute("INSERT INTO members (name) VALUES ('quillbot')")
        for name in SOURCES:
            assert advance_watermark(db, name, START)
        db.commit()
        yield db


def failed_sync(conn: sqlite3.Connection, bad: dict, field: str, end: datetime) -> None:
    with patch.object(clock, "now", lambda: end), serve(bad):
        result = _capture_json(["sync"])
    for name in SOURCES:
        source(result["sources"][name], "failed", START, end, START, False)
        assert get_watermark(conn, name) == START
    assert_reason(result["sources"]["linear"]["reason"], bad["identifier"], field)
    assert rows(conn) == []


def test_blank_update_holds_both_watermarks(conn: sqlite3.Connection) -> None:
    bad = fern_issue(13, "In Progress", updatedAt="")
    failed_sync(conn, bad, "updatedAt", NOON)


def test_date_only_completion_holds_both_watermarks(conn: sqlite3.Connection) -> None:
    bad = fern_issue(21, completedAt="2030-03-01")
    failed_sync(conn, bad, "completedAt", NOON)


def test_numeric_completion_fails_two_day_backfill(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str],
) -> None:
    bad = fern_issue(14, completedAt=42)
    with (
        patch.object(clock, "now", lambda: NOON + 2 * DAY),
        serve(bad),
        pytest.raises(SystemExit) as exc,
    ):
        main(["sync", "backfill", "--days", "2", "--json"])
    assert exc.value.code == 1
    output = capsys.readouterr()
    assert "linear: failed" in output.err.lower()
    assert_reason(output.err, "FN-14", "completedAt")
    assert json.loads(output.out) == []
    assert rows(conn) == []
    for name in SOURCES:
        assert get_watermark(conn, name) == START


def test_retry_credits_only_the_completion_day(conn: sqlite3.Connection) -> None:
    bad = fern_issue(15, updatedAt="2030-03-02T10:00:00Z", completedAt="not-a-date")
    failed_sync(conn, bad, "completedAt", NOON + DAY)

    corrected = dict(bad, completedAt="2030-03-01T09:00:00Z")
    later = NOON + DAY + HOUR
    with patch.object(clock, "now", lambda: later), serve(corrected):
        result = _capture_json(["sync"])
    for name in SOURCES:
        source(result["sources"][name], "complete", START, later, later, True)
        assert get_watermark(conn, name) == later
    stored = rows(conn)
    assert [(row["date"], json.loads(row["metrics"])["issues_completed"]) for row in stored] == [
        ("2030-03-01", 1), ("2030-03-02", 0),
    ]
    assert [json.loads(row["metrics"])["issues_touched"] for row in stored] == [0, 1]

    with patch.object(clock, "now", lambda: later), serve(corrected):
        _capture_json(["sync", "--since", START.isoformat()])
    assert rows(conn) == stored
