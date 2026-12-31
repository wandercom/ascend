"""Only complete Linear history can advance sync or publish snapshots."""

import json
import re
import sqlite3
from collections import Counter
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
from ascend.sync_state import advance_watermark, get_watermark
from tests.test_linear_window import page, transition
from tests.test_reports import _add_snapshot, _capture_json, isolated_home as isolated_home
from tests.test_sync_watermark_backfill import rows

from .sync_watermark_support import DAY, HOUR, source, utc

START = datetime(2026, 8, 3, 9, tzinfo=UTC)
END = START + HOUR
REOPENED = START.replace(minute=30)
SOURCES = ("linear", "snapshots")
PAGINATION = r"cursor|paginat|page|continu"
SEVEN = {"id": "7", "identifier": "MIST-7", "assignee": {"name": "Nemi"}}
EIGHT = {"id": "8", "identifier": "MIST-8", "assignee": {"name": "Nemi"}}
FIRST = {**EIGHT, "history": {"nodes": [transition(START, "started", "completed")]}}


@pytest.fixture
def conn(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[sqlite3.Connection]:
    settings = config.AscendConfig(
        timezone="UTC", linear_team_ids=["Mist"], linear_api_key_env="ASCEND_TEST_LINEAR",
        slack_bot_token_env="ASCEND_TEST_SLACK",
    )
    config.save_config(settings)
    monkeypatch.setenv(settings.linear_api_key_env, "fixture")
    monkeypatch.setattr(clock, "now", lambda: END)
    monkeypatch.setattr(sync_sources, "github_read", lambda run, window: GithubRead(window=window))
    with closing(init_db(isolated_home / "ascend.db")) as db:
        db.execute("INSERT INTO members (name) VALUES ('Nemi')")
        for name in SOURCES:
            assert advance_watermark(db, name, START)
        db.commit()
        yield db


@contextmanager
def serve(*pages: dict) -> Iterator[list[dict]]:
    """Keep the issue read complete even when a history page is broken."""
    replies = iter(pages)
    calls = []

    def graphql(api_key: str, query: str, variables: dict, **options: int) -> dict:
        calls.append(variables.copy())
        if "history" in query:
            return next(replies, page([]))
        return page([
            {**EIGHT, "updatedAt": START.isoformat()},
            {**SEVEN, "updatedAt": REOPENED.isoformat()},
        ])

    with patch.object(linear, "_graphql", graphql):
        yield calls


def assert_requests(calls: list[dict], cursors: list[str | None], since: datetime = START) -> None:
    assert [v["teamId"] for v in calls if "assignee" not in v] == ["Mist"]
    history = [v for v in calls if "assignee" in v]
    assert [(v["teamId"], v["assignee"], v.get("cursor")) for v in history] == [
        ("Mist", "Nemi", cursor) for cursor in cursors
    ]
    assert all(utc(v["after"]) == since for v in calls)


def assert_held(conn: sqlite3.Connection, result: dict, before: list[dict]) -> str:
    for name in SOURCES:
        source(result["sources"][name], "failed", START, END, START, False)
        assert get_watermark(conn, name) == START
    assert rows(conn) == before
    reason = result["sources"]["linear"]["reason"]
    assert reason and re.search(PAGINATION, reason, re.I), reason
    return reason


def failed_sync(conn: sqlite3.Connection, *pages: dict, cursors: tuple[str, ...] = ()) -> None:
    with serve(*pages) as calls:
        result = _capture_json(["sync"])
    assert_requests(calls, [None, *cursors])
    assert_held(conn, result, [])


def missing_cursor() -> dict:
    return {"issues": {"nodes": [FIRST], "pageInfo": {"hasNextPage": True}}}


def test_missing_cursor_holds_both_watermarks(conn: sqlite3.Connection) -> None:
    failed_sync(conn, missing_cursor())


def test_null_cursor_is_not_an_end(conn: sqlite3.Connection) -> None:
    info = {"hasNextPage": True, "endCursor": None}
    failed_sync(conn, {"issues": {"nodes": [], "pageInfo": info}})


def test_empty_cursor_is_not_an_end(conn: sqlite3.Connection) -> None:
    failed_sync(conn, page([FIRST], ""))


def test_whitespace_cursor_is_never_requested(conn: sqlite3.Connection) -> None:
    failed_sync(conn, page([FIRST], "  \t "), page([]))


def test_repeated_cursor_stops_before_refetch(conn: sqlite3.Connection) -> None:
    failed_sync(conn, page([FIRST], "amber"), page([], "amber"), cursors=("amber",))


def test_cursor_cycle_preserves_snapshots(conn: sqlite3.Connection, isolated_home: Path) -> None:
    _add_snapshot(isolated_home, 1, "2026-08-02", {"reopened": 1}, 0)
    before = rows(conn)
    assert len(before) == 1
    with serve(page([FIRST], "amber"), page([], "violet"), page([], "amber")) as calls:
        result = _capture_json(["sync"])
    assert_requests(calls, [None, "amber", "violet"])
    reason = assert_held(conn, result, before)
    assert "history" in reason.lower()


def test_empty_history_without_page_info_fails(conn: sqlite3.Connection) -> None:
    failed_sync(conn, {"issues": {"nodes": []}})


@pytest.mark.parametrize("info", [{}, {"hasNextPage": 0}], ids=["missing-flag", "numeric-flag"])
def test_history_requires_an_explicit_end(conn: sqlite3.Connection, info: dict) -> None:
    last = {"issues": {"nodes": [], "pageInfo": info}}
    failed_sync(conn, page([FIRST], "amber"), last, cursors=("amber",))


def test_backfill_rejects_numeric_cursor(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str],
) -> None:
    with serve(page([], 17), page([])) as calls, pytest.raises(SystemExit) as exc:
        main(["sync", "backfill", "--days", "2", "--json"])
    assert exc.value.code == 1
    assert_requests(calls, [None], START.replace(hour=0) - 2 * DAY)
    output = capsys.readouterr()
    assert "linear: failed" in output.err.lower()
    assert re.search(PAGINATION, output.err, re.I), output.err
    assert json.loads(output.out) == []
    assert rows(conn) == []
    for name in SOURCES:
        assert get_watermark(conn, name) == START


def test_retry_recovers_the_hidden_reopening_once(conn: sqlite3.Connection) -> None:
    failed_sync(conn, missing_cursor())
    later = END + HOUR
    hidden = {**SEVEN, "history": {"nodes": [transition(REOPENED)]}}
    corrected = [page([FIRST], "amber"), page([hidden])]
    with patch.object(clock, "now", lambda: later), serve(*corrected) as calls:
        result = _capture_json(["sync"])
    assert_requests(calls, [None, "amber"])
    for name in SOURCES:
        source(result["sources"][name], "complete", START, later, later, True)
        assert get_watermark(conn, name) == later
    stored, = rows(conn)
    assert (utc(stored["window_start"]), utc(stored["window_end"])) == (START, later)
    metrics = json.loads(stored["metrics"])
    assert metrics["reopened"] == 1
    assert metrics["issues_touched"] == 2

    with patch.object(clock, "now", lambda: later), serve(*corrected) as replay:
        _capture_json(["sync", "--since", START.isoformat()])
    assert_requests(replay, [None, "amber"])
    assert rows(conn) == [stored]


def test_sync_counts_reopenings_from_both_history_pages(conn: sqlite3.Connection) -> None:
    first = {**EIGHT, "history": {"nodes": [transition(START)]}}
    second = {**SEVEN, "history": {"nodes": [
        transition(REOPENED), transition(START, "completed", "completed"),
    ]}}
    last = page([second])
    last["issues"]["pageInfo"]["endCursor"] = "violet"
    with serve(page([first], "amber"), last) as calls:
        result = _capture_json(["sync"])
    assert_requests(calls, [None, "amber"])
    for name in SOURCES:
        source(result["sources"][name], "complete", START, END, END, True)
    stored, = rows(conn)
    assert json.loads(stored["metrics"])["reopened"] == 2


@pytest.mark.parametrize("broken", [False, True], ids=["complete", "missing-end"])
def test_each_member_and_team_has_its_own_history(conn: sqlite3.Connection, broken: bool) -> None:
    teams = ["Mist", "Dew"]
    settings = config.load_config()
    settings.linear_team_ids = teams
    config.save_config(settings)
    conn.execute("INSERT INTO members (name) VALUES ('Rill')")
    conn.commit()
    calls = []

    def graphql(api_key: str, query: str, variables: dict, **options: int) -> dict:
        if "assignee" not in variables:
            return page([])
        team, member = variables["teamId"], variables["assignee"]
        cursor = variables.get("cursor")
        calls.append((team, member, cursor))
        if cursor is None:
            return page([], "amber")
        if broken and (team, member) == ("Dew", "Rill"):
            return {"issues": {"nodes": []}}
        return page([])

    with patch.object(linear, "_graphql", graphql):
        result = _capture_json(["sync"])
    if broken:
        assert ("Dew", "Rill", "amber") in calls
        assert_held(conn, result, [])
    else:
        assert Counter(calls) == Counter(
            (team, member, cursor) for team in teams for member in ("Nemi", "Rill")
            for cursor in (None, "amber")
        )
        for name in SOURCES:
            source(result["sources"][name], "complete", START, END, END, True)
        assert [json.loads(row["metrics"])["reopened"] for row in rows(conn)] == [0, 0]
