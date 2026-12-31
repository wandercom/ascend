"""Bug share in a fixed snapshot is the fraction of completed issues labelled bugs."""

import json
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ascend.config import AscendConfig
from ascend.db import get_connection, init_db
from ascend.integrations import linear
from ascend.integrations.snapshot import take_snapshot
from tests.sync_watermark_support import DAY, HOUR
from tests.test_linear_window import page
from tests.test_sync_watermark_daily import issue

START = datetime(2026, 6, 8, tzinfo=UTC)
NOON = START + 12 * HOUR


@pytest.fixture
def stored_metrics(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., dict]:
    path = tmp_path / "snapshot.db"
    day = START.date().isoformat()
    monkeypatch.setenv("ASCEND_TEST_LINEAR", "fixture")

    def take(**teams: list[dict]) -> dict:
        def fetch(key, query, variables):
            if "assignee" in variables:
                return page([])  # No reopen history.
            return page(teams[variables["teamId"]])

        monkeypatch.setattr(linear, "_graphql", fetch)
        config = AscendConfig(
            linear_team_ids=list(teams), linear_api_key_env="ASCEND_TEST_LINEAR",
        )
        with closing(init_db(path)) as conn:
            conn.execute("INSERT INTO members (id, name) VALUES (1, 'quillbot')")
            result = take_snapshot(
                1, "quillbot", None, conn, config, since=START, until=START + DAY, date_str=day,
            )
            assert result["errors"] == []

        with closing(get_connection(path)) as reader:
            row, = reader.execute(
                "SELECT metrics FROM performance_snapshots WHERE member_id = 1 AND date = ?",
                (day,),
            )
        metrics = json.loads(row["metrics"])
        for key in ("issues_completed", "bug_share"):
            assert result["metrics"][key] == metrics[key]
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
