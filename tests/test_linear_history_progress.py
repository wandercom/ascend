"""Only a complete reopen history can advance Linear and snapshot watermarks."""

import json
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from ascend.commands.sync_sources import SyncRun, linear_source, snapshots_source
from ascend.config import AscendConfig
from ascend.db import init_db
from ascend.integrations import linear
from ascend.integrations.github_window import GithubRead
from ascend.integrations.linear_window import LinearRead, read_linear
from ascend.sync_state import advance_watermark, get_watermark
from ascend.sync_windows import WindowRequest
from tests import test_linear_history_watermarks as watermarks
from tests.test_linear_window import history, page, transition
from tests.test_sync_watermark_backfill import rows

from .sync_watermark_support import HOUR, source, utc

START = datetime(2031, 4, 7, 8, tzinfo=UTC)
REOPENED = START + 2 * HOUR
NOON = START + 4 * HOUR
SOURCES = ("linear", "snapshots")
FIRST = history("1", transition(START, "started", "completed"))


def missing_cursor() -> dict:
    return {"issues": {"nodes": [FIRST], "pageInfo": {"hasNextPage": True}}}


def read(*pages: dict, since: datetime = START, cursors: tuple[str, ...] = ()) -> LinearRead:
    """Serve a complete issue read and record only the history requests."""
    replies = iter(pages)
    calls = []

    def graphql(api_key: str, query: str, variables: dict, **options: int) -> dict:
        if "assignee" not in variables:
            return page([
                {"id": "1", "assignee": {"name": "A"}, "updatedAt": START.isoformat()},
                {"id": "2", "assignee": {"name": "A"}, "updatedAt": REOPENED.isoformat()},
            ])
        calls.append(variables.copy())
        return next(replies, page([]))

    with patch.object(linear, "_graphql", graphql):
        result = read_linear("fixture", ["Fern"], ["A"], since)
    assert [(v["teamId"], v["assignee"], v.get("cursor")) for v in calls] == [
        ("Fern", "A", cursor) for cursor in (None, *cursors)
    ]
    assert all(utc(v["after"]) == since for v in calls)
    return result


def assert_failed(result: LinearRead) -> None:
    assert result.status == "failed"
    assert result.reason and "Fern" in result.reason
    assert "history" in result.reason.lower()


def test_missing_cursor_fails_the_history_read() -> None:
    assert_failed(read(missing_cursor()))


def test_numeric_cursor_stops_before_another_request() -> None:
    assert_failed(read(page([FIRST], 17)))


def test_null_cursor_is_not_an_end() -> None:
    info = {"hasNextPage": True, "endCursor": None}
    assert_failed(read({"issues": {"nodes": [FIRST], "pageInfo": info}}))


def test_empty_cursor_is_not_an_end() -> None:
    assert_failed(read(page([FIRST], "")))


def test_whitespace_cursor_is_never_requested() -> None:
    assert_failed(read(page([FIRST], "  \t ")))


def test_repeated_cursor_stops_before_refetch() -> None:
    assert_failed(read(page([FIRST], "red"), page([], "red"), cursors=("red",)))


def test_cursor_cycle_fails_on_the_third_reply() -> None:
    pages = [page([FIRST], "red"), page([], "blue"), page([], "red")]
    assert_failed(read(*pages, cursors=("red", "blue")))


def test_second_team_can_reuse_a_cursor_but_must_reach_its_own_end() -> None:
    pages = [page([], "red"), page([]), page([], "red"), watermarks.missing_cursor()]
    with watermarks.serve(*pages) as calls:
        result = read_linear("fixture", ["Mist", "Fern"], ["Nemi"], watermarks.START)
    assert [(v["teamId"], v.get("cursor")) for v in calls if "assignee" in v] == [
        ("Mist", None), ("Mist", "red"), ("Fern", None), ("Fern", "red"),
    ]
    assert_failed(result)


def test_empty_issue_list_without_page_info_fails() -> None:
    assert_failed(read({"issues": {"nodes": []}}))


def test_null_nodes_fail_even_on_the_last_page() -> None:
    assert_failed(read(page(None)))


def test_missing_nodes_fail_even_on_the_last_page() -> None:
    assert_failed(read({"issues": {"pageInfo": {"hasNextPage": False}}}))


def test_issue_list_cannot_be_an_object() -> None:
    assert_failed(read(page({"id": "1"})))


@pytest.mark.parametrize("info", [
    None, ["hasNextPage"], {}, {"hasNextPage": None}, {"hasNextPage": 0},
    {"hasNextPage": 1, "endCursor": "blue"},
], ids=["null-info", "list-info", "missing-flag", "null-flag", "zero-flag", "one-flag"])
def test_each_page_requires_a_boolean_has_next_page(info: object) -> None:
    last = {"issues": {"nodes": [], "pageInfo": info}}
    assert_failed(read(page([FIRST], "red"), last, cursors=("red",)))


def test_explicit_last_page_can_be_empty_and_have_a_cursor() -> None:
    last = page([])
    last["issues"]["pageInfo"]["endCursor"] = "blue"
    first = page([history("2", transition(REOPENED))], "red")
    result = read(first, page([FIRST], "green"), last, cursors=("red", "green"))
    assert result.status == "complete"
    assert result.reopens["A"] == [REOPENED]


@pytest.fixture
def run(tmp_path: Path) -> Iterator[SyncRun]:
    config = AscendConfig(timezone="UTC", linear_team_ids=["Fern"])
    with closing(init_db(tmp_path / "ascend.db")) as conn:
        conn.execute("INSERT INTO members (id, name) VALUES (1, 'A')")
        for name in SOURCES:
            assert advance_watermark(conn, name, START)
        conn.commit()
        yield SyncRun(
            conn=conn, config=config, zone=UTC, run_start=NOON,
            request=WindowRequest(), roster=[{"id": 1, "name": "A"}],
        )


def sync(run: SyncRun, *pages: dict, cursors: tuple[str, ...] = ()) -> dict:
    """Exercise read_linear directly because the CLI has a separate history reader."""
    linear_window = run.window("linear")
    snapshot_window = run.window("snapshots")
    result = read(*pages, since=linear_window.since, cursors=cursors)
    report = linear_source(run, result, linear_window)
    github = GithubRead(window=snapshot_window)
    _, snapshots = snapshots_source(run, github, result, snapshot_window)
    return {"linear": report["source"], "snapshots": snapshots.as_json()}


def test_broken_history_holds_both_marks_and_retry_recovers_one_reopening(run: SyncRun) -> None:
    failed = sync(run, missing_cursor())
    assert rows(run.conn) == []
    for name in SOURCES:
        source(failed[name], "failed", START, NOON, START, False)
        assert get_watermark(run.conn, name) == START

    run.run_start = NOON + HOUR
    corrected = [page([FIRST], "red"), page([history("2", transition(REOPENED))])]
    recovered = sync(run, *corrected, cursors=("red",))
    for name in SOURCES:
        source(recovered[name], "complete", START, run.run_start, run.run_start, True)
        assert get_watermark(run.conn, name) == run.run_start
    stored, = rows(run.conn)
    assert (utc(stored["window_start"]), utc(stored["window_end"])) == (START, run.run_start)
    assert json.loads(stored["metrics"])["reopened"] == 1

    run.request = WindowRequest(since=START)
    replay = sync(run, *corrected, cursors=("red",))
    for name in SOURCES:
        source(replay[name], "complete", START, run.run_start, run.run_start, False)
    assert rows(run.conn) == [stored]
