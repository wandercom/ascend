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


def test_one_issue_reopened_twice_counts_both_transitions(stored_metrics) -> None:
    twice = _reopened(
        1, START + 9 * HOUR,
        transition(START + 11 * HOUR, "started", "completed"),
        transition(START + 14 * HOUR),
    )
    metrics = stored_metrics(Reed=[twice])
    assert metrics["reopened"] == 2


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
    _, metrics = stored_snapshot(["Reed"])
    assert (metrics["issues_completed"], metrics["bug_share"]) == (1, 1.0)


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
