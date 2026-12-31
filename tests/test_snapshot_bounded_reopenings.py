"""Fixed snapshots count distinct Linear reopenings at their transition times."""

import json
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ascend.config import AscendConfig
from ascend.db import get_connection, init_db
from ascend.integrations import linear
from ascend.integrations.snapshot import take_snapshot
from tests.sync_watermark_support import DAY, HOUR
from tests.test_linear_window import page, transition
from tests.test_snapshot_completed_bug_share import (
    NOON,
    START,
    _recent_page,
    stored_snapshot as stored_snapshot,
)
from tests.test_sync_watermark_daily import issue


def _reopened(n: int, at: datetime, *later: dict) -> dict:
    item = issue(n, at, "In Progress", "task")
    events = [transition(at), *later]
    item["history"]["nodes"] = events
    item["updatedAt"] = events[-1]["createdAt"]
    return item


def _serve(monkeypatch: pytest.MonkeyPatch, teams: dict[str, list[dict]]) -> None:
    def fetch(key: str, query: str, variables: dict) -> dict:
        items = teams[variables["teamId"]]
        if "history" not in query:
            recent = [{k: v for k, v in item.items() if k != "history"} for item in items]
            return _recent_page(recent, variables)

        # Linear filters issues by updatedAt, but returns their whole history.
        fields = ["identifier", "assignee", "history"]
        if "after" in variables:
            items = _recent_page(items, variables)["issues"]["nodes"]
            fields.append("id")
        return page([{field: item[field] for field in fields} for item in items])

    monkeypatch.setattr(linear, "_graphql", fetch)


@pytest.fixture
def stored_metrics(stored_snapshot, monkeypatch: pytest.MonkeyPatch) -> Callable[..., dict]:
    def take(*, since: datetime = START, **teams: list[dict]) -> dict:
        _serve(monkeypatch, teams)
        result, metrics = stored_snapshot(list(teams), since)
        assert result["errors"] == []
        assert result["metrics"]["reopened"] == metrics["reopened"]
        return metrics

    return take


def test_reopening_at_end_is_excluded(stored_metrics) -> None:
    metrics = stored_metrics(Reed=[_reopened(1, START + DAY)])
    assert metrics["reopened"] == 0


def test_reopening_at_start_counts_but_june_10_does_not(stored_metrics) -> None:
    first = _reopened(1, START)
    first["updatedAt"] = (NOON + DAY).isoformat()
    metrics = stored_metrics(Reed=[first, _reopened(2, START + 2 * DAY)])
    assert metrics["reopened"] == 1


def test_recent_edit_does_not_credit_a_reopening_before_start(stored_metrics) -> None:
    earlier = _reopened(1, START - HOUR)
    earlier["updatedAt"] = NOON.isoformat()
    metrics = stored_metrics(Reed=[earlier])
    assert metrics["reopened"] == 0


def test_same_reopening_across_teams_counts_once(stored_metrics) -> None:
    shared = dict(_reopened(1, NOON), identifier="REED-1")
    metrics = stored_metrics(Reed=[shared], Moss=[dict(shared, identifier="MOSS-1")])
    assert metrics["reopened"] == 1


def test_distinct_issues_reopened_at_the_same_time_both_count(stored_metrics) -> None:
    metrics = stored_metrics(Reed=[_reopened(1, NOON)], Moss=[_reopened(2, NOON)])
    assert metrics["reopened"] == 2


@pytest.mark.parametrize(
    "first, second, expected",
    [
        ({"id": " "}, {"id": " "}, 2),
        ({"id": None, "identifier": " "}, {"id": None, "identifier": " "}, 2),
        ({"id": "ORB-2"}, {"id": None}, 2),
        ({"id": 0}, {"id": 0}, 1),
    ],
    ids=["blank-ids", "anonymous", "id-vs-identifier", "zero-id"],
)
def test_legacy_issue_keys_at_the_same_time(stored_metrics, first, second, expected) -> None:
    metrics = stored_metrics(
        Reed=[dict(_reopened(1, NOON), **first)],
        Moss=[dict(_reopened(2, NOON), **second)],
    )
    assert metrics["reopened"] == expected


def test_one_issue_reopened_twice_counts_both_transitions(stored_metrics) -> None:
    twice = _reopened(
        1, START + 9 * HOUR,
        transition(START + 11 * HOUR, "started", "completed"),
        transition(START + 14 * HOUR),
    )
    metrics = stored_metrics(Reed=[twice])
    assert metrics["reopened"] == 2


@pytest.mark.parametrize("newer_edits", [0, 50], ids=["first-page", "second-page"])
def test_reopening_behind_newer_edits(stored_snapshot, monkeypatch, newer_edits) -> None:
    item = _reopened(1, NOON)
    item["updatedAt"] = (NOON + newer_edits * HOUR).isoformat()
    edits = [
        {"createdAt": (NOON + n * HOUR).isoformat(), "fromState": None, "toState": None}
        for n in range(newer_edits, 0, -1)
    ]
    events = [*edits, *item.pop("history")["nodes"]]
    requests = []

    def fetch(key, query, variables):
        if "history" not in query:
            return _recent_page([item], variables)
        if "teamId" in variables:
            history = page(events[:50], "older" if len(events) > 50 else None)["issues"]
            if query.count("pageInfo") < 2:  # The nested cursor was not requested.
                del history["pageInfo"]
            return page([dict(item, history=history)])
        requests.append((variables["issueId"], variables["cursor"]))
        assert "after:$cursor" in "".join(query.split())
        return {"issue": {"history": page(events[50:])["issues"]}}

    monkeypatch.setattr(linear, "_graphql", fetch)
    result, metrics = stored_snapshot(["Reed"])
    assert result["errors"] == []
    assert result["metrics"]["reopened"] == metrics["reopened"] == 1
    assert requests == ([(item["id"], "older")] if newer_edits else [])


def test_issue_list_and_each_history_have_independent_cursors(stored_snapshot, monkeypatch) -> None:
    first, second = _reopened(1, NOON), _reopened(2, NOON)
    for item in (first, second):
        item["history"] = page([transition(NOON)], "next")["issues"]
    other = dict(first, id="other", assignee={"name": "someone else"})
    completed = transition(START + HOUR, "started", "completed")
    issues = {None: page([first, other], "next"), "next": page([second])}
    histories = {
        (first["id"], "next"): page([completed], "older"),
        (first["id"], "older"): page([transition(START)]),
        (second["id"], "next"): page([completed, transition(START - HOUR)]),
    }

    def fetch(key, query, variables):
        if "history" not in query:
            return _recent_page([first, second], variables)
        if "teamId" in variables:
            return issues.pop(variables.get("cursor"))
        reply = histories.pop((variables["issueId"], variables["cursor"]))
        return {"issue": {"history": reply["issues"]}}

    monkeypatch.setattr(linear, "_graphql", fetch)
    result, metrics = stored_snapshot(["Reed"])
    assert result["errors"] == []
    assert result["metrics"]["reopened"] == metrics["reopened"] == 3
    assert not issues and not histories


def test_reopening_after_local_day_is_excluded(stored_metrics) -> None:
    since = START.replace(tzinfo=timezone(5 * HOUR))
    metrics = stored_metrics(since=since, Reed=[_reopened(1, START + 20 * HOUR)])
    assert metrics["reopened"] == 0


def test_local_midnight_includes_reopening_on_previous_utc_date(stored_metrics) -> None:
    since = START.replace(tzinfo=timezone(5 * HOUR))
    metrics = stored_metrics(since=since, Reed=[_reopened(1, START - 5 * HOUR)])
    assert metrics["reopened"] == 1


def test_reopened_work_does_not_dilute_completed_bug_share(stored_metrics) -> None:
    metrics = stored_metrics(Reed=[
        _reopened(1, NOON),
        issue(2, NOON, "Done", "bug"),
        issue(3, NOON, "Done", "feature"),
        issue(4, START + DAY, "Done", "feature"),
    ])
    assert metrics["reopened"] == 1
    assert (metrics["issues_completed"], metrics["bug_share"]) == (2, 0.5)


@pytest.mark.parametrize("failure", ["missing", "exception"])
def test_history_failure_preserves_completed_work(stored_snapshot, monkeypatch, failure) -> None:
    def fetch(key, query, variables):
        if "history" in query:
            if failure == "exception":
                raise RuntimeError("history read failed")
            return None
        return _recent_page([issue(1, NOON, "Done", "bug")], variables)

    monkeypatch.setattr(linear, "_graphql", fetch)
    result, metrics = stored_snapshot(["Reed"])
    assert result["errors"] == [
        "linear reopened: history read failed" + (" for Reed" if failure == "missing" else "")
    ]
    assert result["metrics"]["reopened"] == metrics["reopened"] == 0
    assert (metrics["issues_completed"], metrics["bug_share"]) == (1, 1.0)


@pytest.mark.parametrize("connection", ["issues", "history"])
def test_later_page_failure_keeps_earlier_reopening(
    stored_snapshot, monkeypatch, connection,
) -> None:
    item = _reopened(1, NOON)
    if connection == "history":
        item["history"] = page([transition(NOON)], "older")["issues"]

    def fetch(key, query, variables):
        if "history" not in query:
            return _recent_page([issue(2, NOON, "Done", "bug")], variables)
        if "cursor" in variables:
            return None
        return page([item], "next" if connection == "issues" else None)

    monkeypatch.setattr(linear, "_graphql", fetch)
    result, metrics = stored_snapshot(["Reed"])
    assert result["errors"] == ["linear reopened: history read failed for Reed"]
    assert result["metrics"]["reopened"] == metrics["reopened"] == 1
    assert (metrics["issues_completed"], metrics["bug_share"]) == (1, 1.0)


@pytest.mark.parametrize("cursor", [None, "", "  ", 1, "older"])
def test_broken_history_cursor_keeps_sibling_issue(stored_snapshot, monkeypatch, cursor) -> None:
    first, second = _reopened(1, NOON), _reopened(2, NOON)
    first["history"] = page([transition(NOON)], "older")["issues"]
    requests = []

    def fetch(key, query, variables):
        if "history" not in query:
            return _recent_page([first, second], variables)
        if "teamId" in variables:
            return page([first, second])
        requests.append(variables["cursor"])
        if len(requests) > 1:
            return None
        info = {"hasNextPage": True, "endCursor": cursor}
        return {"issue": {"history": {"nodes": [], "pageInfo": info}}}

    monkeypatch.setattr(linear, "_graphql", fetch)
    result, metrics = stored_snapshot(["Reed"])
    assert result["errors"] == ["linear reopened: history read failed for Reed"]
    assert result["metrics"]["reopened"] == metrics["reopened"] == 2
    assert requests == ["older"]


@pytest.mark.parametrize(
    "until, expected",
    [(NOON, 0), (START + DAY, 1), (None, 2)],
    ids=["noon", "midnight", "open-ended"],
)
def test_explicit_end_and_open_ended_issue_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, until: datetime | None, expected: int,
) -> None:
    twice = _reopened(
        1, NOON + HOUR,
        transition(START + DAY, "started", "completed"),
        transition(NOON + DAY),
    )
    _serve(monkeypatch, {"Reed": [twice, _reopened(2, START + 2 * DAY)]})
    config = AscendConfig(linear_team_ids=["Reed"], linear_api_key_env="ASCEND_TEST_LINEAR")
    monkeypatch.setenv(config.linear_api_key_env, "fixture")
    path = tmp_path / "snapshot.db"
    day = START.date().isoformat()
    with closing(init_db(path)) as conn:
        conn.execute("INSERT INTO members (id, name) VALUES (1, 'quillbot')")
        result = take_snapshot(
            1, "quillbot", None, conn, config, since=START, until=until, date_str=day,
        )
    with closing(get_connection(path)) as reader:
        row, = reader.execute(
            "SELECT metrics FROM performance_snapshots WHERE member_id = 1 AND date = ?",
            (day,),
        )
    assert result["errors"] == []
    assert result["metrics"]["reopened"] == expected
    assert json.loads(row["metrics"])["reopened"] == expected
