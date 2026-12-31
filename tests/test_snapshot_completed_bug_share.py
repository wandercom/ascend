"""Bug share in a fixed snapshot is the fraction of completed issues labelled bugs."""

import json
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timezone
from pathlib import Path

import pytest

from ascend.config import AscendConfig
from ascend.db import get_connection, init_db
from ascend.integrations import linear
from ascend.integrations.completed_work import completed_issues
from ascend.integrations.snapshot import take_snapshot
from tests.sync_watermark_support import DAY, HOUR, utc
from tests.test_linear_window import page
from tests.test_sync_watermark_daily import issue

START = datetime(2026, 6, 8, tzinfo=UTC)
NOON = START + 12 * HOUR


def _recent_page(issues: list[dict], variables: dict, cursor: str | None = None) -> dict:
    after = utc(variables["after"])
    recent = [item for item in issues if datetime.fromisoformat(item["updatedAt"]) >= after]
    return page(recent, cursor)


@pytest.fixture
def stored_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., tuple[dict, dict]]:
    path = tmp_path / "snapshot.db"
    monkeypatch.setenv("ASCEND_TEST_LINEAR", "fixture")

    def take(team_ids: list[str], since: datetime = START) -> tuple[dict, dict]:
        day = since.date().isoformat()
        config = AscendConfig(
            linear_team_ids=team_ids, linear_api_key_env="ASCEND_TEST_LINEAR",
        )
        with closing(init_db(path)) as conn:
            conn.execute("INSERT INTO members (id, name) VALUES (1, 'quillbot')")
            result = take_snapshot(
                1, "quillbot", None, conn, config, since=since, until=since + DAY, date_str=day,
            )

        with closing(get_connection(path)) as reader:
            row, = reader.execute(
                "SELECT metrics FROM performance_snapshots WHERE member_id = 1 AND date = ?",
                (day,),
            )
        metrics = json.loads(row["metrics"])
        for key in ("issues_completed", "bug_share"):
            assert result["metrics"][key] == metrics[key]
        return result, metrics

    return take


@pytest.fixture
def stored_metrics(stored_snapshot, monkeypatch: pytest.MonkeyPatch) -> Callable[..., dict]:
    def take(*, since: datetime = START, **teams: list[dict]) -> dict:
        def fetch(key, query, variables):
            if "assignee" in variables:
                return page([])  # No reopen history.
            return _recent_page(teams[variables["teamId"]], variables)

        monkeypatch.setattr(linear, "_graphql", fetch)
        result, metrics = stored_snapshot(list(teams), since)
        assert result["errors"] == []
        return metrics

    return take


def test_in_progress_feature_does_not_dilute_bug_share(stored_metrics) -> None:
    metrics = stored_metrics(east=[
        issue(1, NOON, "Done", "bug"),
        issue(2, NOON, "In Progress", "feature"),
    ])
    assert (metrics["issues_completed"], metrics["bug_share"]) == (1, 1.0)


def test_in_progress_bugs_do_not_raise_bug_share(stored_metrics) -> None:
    metrics = stored_metrics(east=[
        issue(1, NOON, "Done", "feature"),
        issue(2, NOON, "In Progress", "bug"),
        issue(3, NOON, "In Progress", "bug"),
    ])
    assert (metrics["issues_completed"], metrics["bug_share"]) == (1, 0.0)


def test_same_issue_id_across_teams_counts_once(stored_metrics) -> None:
    bug = dict(issue(7, NOON, "Done", "bug"), id="Q7")
    feature = issue(8, NOON, "Done", "feature")
    metrics = stored_metrics(east=[bug], west=[dict(bug, identifier="WEST-7"), feature])
    assert (metrics["issues_completed"], metrics["bug_share"]) == (2, 0.5)


@pytest.mark.parametrize("feature_edit", [NOON, NOON + DAY], ids=["same-day", "next-day"])
def test_edits_do_not_move_completions_between_days(stored_metrics, feature_edit: datetime) -> None:
    bug = issue(1, NOON - DAY, "Done", "bug")
    bug["updatedAt"] = NOON.isoformat()
    feature = issue(2, NOON, "Done", "feature")
    feature["updatedAt"] = feature_edit.isoformat()
    metrics = stored_metrics(east=[bug, feature])
    assert (metrics["issues_completed"], metrics["bug_share"]) == (1, 0.0)


def test_completion_window_includes_start_and_excludes_end(stored_metrics) -> None:
    metrics = stored_metrics(east=[
        issue(1, START, "Done", "bug"),
        issue(2, START + DAY, "Done", "feature"),
    ])
    assert (metrics["issues_completed"], metrics["bug_share"]) == (1, 1.0)


def test_workflow_type_takes_precedence_over_display_name(stored_metrics) -> None:
    bug = issue(1, NOON, "In Progress", "bug")
    bug["state"]["name"] = "Complete"
    feature = issue(2, NOON, "Done", "feature")
    feature["state"]["name"] = "Shipped"
    metrics = stored_metrics(east=[bug, feature])
    assert (metrics["issues_completed"], metrics["bug_share"]) == (1, 0.0)


def test_completed_type_counts_without_a_completion_timestamp(stored_metrics) -> None:
    bug = issue(1, NOON, "Done", "bug")
    bug["state"]["name"] = "Shipped"
    del bug["completedAt"]
    metrics = stored_metrics(east=[bug])
    assert (metrics["issues_completed"], metrics["bug_share"]) == (1, 1.0)


def test_legacy_issues_without_type_or_completion_time_use_display_name(stored_metrics) -> None:
    bug = issue(1, NOON, "Done", "bug")
    feature = issue(2, NOON, "In Progress", "feature")
    for item in (bug, feature):
        del item["state"]["type"]
        del item["completedAt"]
    metrics = stored_metrics(east=[bug, feature])
    assert (metrics["issues_completed"], metrics["bug_share"]) == (1, 1.0)


def test_no_completions_store_zero_bug_share(stored_metrics) -> None:
    metrics = stored_metrics(east=[issue(1, NOON, "In Progress", "bug")])
    assert (metrics["issues_completed"], metrics["bug_share"]) == (0, 0.0)


@pytest.mark.parametrize("newest_first", [False, True])
@pytest.mark.parametrize("state, count", [("Done", 2), ("In Progress", 1)])
def test_newest_copy_decides_labels_and_reopening(
    stored_metrics, newest_first, state, count,
) -> None:
    old = issue(7, NOON, "Done", "bug")
    new = issue(7, NOON, state, "feature" if state == "Done" else "bug")
    new["updatedAt"] = (NOON + HOUR).astimezone(timezone(-5 * HOUR)).isoformat()
    first, second = (new, old) if newest_first else (old, new)
    metrics = stored_metrics(east=[first], west=[second, issue(8, NOON, "Done", "feature")])
    assert (metrics["issues_completed"], metrics["bug_share"]) == (count, 0.0)


def test_newest_legacy_copy_can_add_a_bug_label(stored_metrics) -> None:
    feature = issue(7, NOON, "Done", "feature")
    legacy = issue(7, NOON + HOUR, "Done", "Urgent BUG")
    del legacy["id"], legacy["state"]["type"], legacy["completedAt"]
    metrics = stored_metrics(east=[feature], west=[legacy, issue(8, NOON, "Done", "feature")])
    assert (metrics["issues_completed"], metrics["bug_share"]) == (2, 0.5)


def test_newer_completion_outside_window_supersedes_old_one(stored_metrics) -> None:
    metrics = stored_metrics(
        east=[issue(7, NOON, "Done", "bug")],
        west=[issue(7, NOON + DAY, "Done", "bug"), issue(8, NOON, "Done", "feature")],
    )
    assert (metrics["issues_completed"], metrics["bug_share"]) == (1, 0.0)


@pytest.mark.parametrize("legacy_first", [False, True])
def test_identifier_only_copy_matches_unique_id(stored_metrics, legacy_first) -> None:
    bug = issue(7, NOON, "Done", "bug")
    legacy = bug.copy()
    del legacy["id"]
    first, second = (legacy, bug) if legacy_first else (bug, legacy)
    metrics = stored_metrics(east=[first], west=[second, issue(8, NOON, "Done", "feature")])
    assert (metrics["issues_completed"], metrics["bug_share"]) == (2, 0.5)


@pytest.mark.parametrize("typed", [False, True])
def test_same_edit_prefers_explicit_completion_over_legacy_fallback(stored_metrics, typed) -> None:
    bug = issue(7, NOON - DAY, "Done", "bug")
    bug["updatedAt"] = NOON.isoformat()
    legacy = dict(bug, state=bug["state"] if typed else {"name": "Done"})
    del legacy["id"], legacy["completedAt"]
    metrics = stored_metrics(east=[legacy], west=[bug, issue(8, NOON, "Done", "feature")])
    assert (metrics["issues_completed"], metrics["bug_share"]) == (1, 0.0)


def test_same_edit_prefers_workflow_type_over_legacy_name(stored_metrics) -> None:
    started = issue(7, NOON, "In Progress", "bug")
    started["state"]["name"] = "Complete"
    legacy = dict(started, state={"name": "Complete"})
    del legacy["id"], legacy["completedAt"]
    metrics = stored_metrics(east=[legacy], west=[started, issue(8, NOON, "Done", "feature")])
    assert (metrics["issues_completed"], metrics["bug_share"]) == (1, 0.0)


def test_ambiguous_identifier_does_not_merge_distinct_ids(stored_metrics) -> None:
    bug = issue(7, NOON, "Done", "bug")
    feature = dict(issue(8, NOON, "Done", "feature"), identifier=bug["identifier"])
    legacy = dict(bug, id=None)
    metrics = stored_metrics(east=[bug, legacy], west=[feature, legacy])
    assert (metrics["issues_completed"], metrics["bug_share"]) == (3, 2 / 3)


def test_legacy_keys_do_not_collide_with_unrelated_ids_or_anonymous_rows() -> None:
    done = {"state": {"name": "DONE"}}
    rows = [
        dict(done, id="ORB-7", identifier="ORB-8"),
        dict(done, identifier="ORB-7"),
        dict(done, id=0, identifier="ORB-9"),
        dict(done, id="", identifier=None),
        dict(done, id=None, identifier=" "),
    ]
    duplicate = dict(done, identifier="ORB-9")
    assert completed_issues(iter([*rows, duplicate]), START) == rows


@pytest.mark.parametrize("failure", ["exception", "partial", "none"])
def test_incomplete_team_read_withholds_bug_share(stored_snapshot, monkeypatch, failure) -> None:
    bug = issue(7, NOON, "Done", "bug")

    def fetch(key, query, variables):
        if "assignee" in variables:
            return page([])
        if variables["teamId"] == "east":
            return _recent_page([bug, issue(8, NOON, "In Progress", "task")], variables)
        if failure == "exception":
            raise RuntimeError("second team failed")
        if failure == "partial":
            return None if "cursor" in variables else _recent_page([bug], variables, "next")
        return page([])

    monkeypatch.setattr(linear, "_graphql", fetch)
    result, metrics = stored_snapshot(["east", "west"])
    assert result["errors"] == (["linear: second team failed"] if failure == "exception" else [])
    assert (metrics["issues_completed"], metrics["issues_in_progress"]) == (1, 1)
    assert result["score"] == 7
    assert metrics["source_availability"]["linear"] == (
        "observed" if failure == "none" else "unavailable"
    )
    assert metrics["bug_share"] == (1.0 if failure == "none" else 0.0)


@pytest.mark.parametrize("offset", [5, -7])
def test_query_starts_at_local_midnight_in_utc(stored_metrics, offset) -> None:
    since = START.replace(tzinfo=timezone(offset * HOUR))
    metrics = stored_metrics(since=since, east=[
        issue(1, since - HOUR, "In Progress", "task"),
        issue(2, since, "Done", "bug"),
        issue(3, since + DAY, "Done", "feature"),
    ])
    assert (metrics["issues_completed"], metrics["bug_share"]) == (1, 1.0)
    assert metrics["issues_in_progress"] == 0
