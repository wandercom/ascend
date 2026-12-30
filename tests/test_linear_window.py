"""Issue attribution, history coverage and daily event counts."""

from unittest.mock import patch

from ascend.integrations import linear
from ascend.integrations.linear_window import (
    LinearRead,
    member_issues,
    read_linear,
    readings,
    slice_metrics,
)
from ascend.sync_windows import Window

from .sync_watermark_support import DAY, HOUR, START

MIDNIGHT = START.replace(hour=0)
TODAY = Window(since=MIDNIGHT, until=MIDNIGHT + DAY)


def page(issues, cursor=None):
    return {"issues": {
        "nodes": issues,
        "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
    }}


def test_overlapping_teams_credit_each_assignee_once_per_issue():
    shared = {"id": "1", "assignee": {"name": "A"}}
    other = {"id": "2", "assignee": {"name": "B"}}
    teams = {"east": page([shared]), "west": page([shared.copy(), other])}

    def fetch(key, query, variables):
        return teams[variables["teamId"]]

    with patch.object(linear, "_graphql", fetch):
        read = read_linear("fixture", ["east", "west"], [], MIDNIGHT)

    assert [i["id"] for i in member_issues(read, "a")] == ["1"]
    assert [i["id"] for i in member_issues(read, "b")] == ["2"]


def transition(at, before="completed", after="started"):
    return {
        "createdAt": at.isoformat(),
        "fromState": {"type": before},
        "toState": {"type": after},
    }


def history(issue_id, *events):
    return {"id": issue_id, "assignee": {"name": "A"}, "history": {"nodes": list(events)}}


def read_history(pages):
    def fetch(key, query, variables):
        if "assignee" not in variables:
            return page([])
        return pages[variables.get("cursor")]

    with patch.object(linear, "_graphql", fetch):
        return read_linear("fixture", ["east"], ["A"], MIDNIGHT)


def test_reopenings_from_both_history_pages():
    read = read_history({
        None: page([history("1", transition(MIDNIGHT + HOUR))], "next"),
        "next": page([history("2", transition(MIDNIGHT + 2 * HOUR))]),
    })

    assert read.status == "complete"
    assert slice_metrics(read, "A", TODAY)["reopened"] == 2


def test_unreadable_history_fails_the_read():
    read = read_history({None: None})

    assert read.status == "failed"


def test_reopenings_require_leaving_completed_within_the_window():
    issue = history(
        "1",
        transition(MIDNIGHT - HOUR),
        transition(MIDNIGHT, "started", "unstarted"),
        transition(MIDNIGHT + HOUR, "unstarted", "completed"),
        transition(MIDNIGHT + 2 * HOUR, "completed", "completed"),
        transition(MIDNIGHT + 3 * HOUR),
        transition(MIDNIGHT + 4 * HOUR, "started", "completed"),
        transition(MIDNIGHT + DAY),
    )
    read = read_history({None: page([issue])})

    assert slice_metrics(read, "A", TODAY)["reopened"] == 1


def test_completion_counts_once_on_the_completion_day():
    read = LinearRead(issues=[{
        "assignee": {"name": "A"},
        "state": {"type": "completed"},
        "completedAt": (MIDNIGHT + HOUR).isoformat(),
        "updatedAt": (MIDNIGHT + DAY + HOUR).isoformat(),
    }])
    tomorrow = Window(since=MIDNIGHT + DAY, until=MIDNIGHT + 2 * DAY)

    assert slice_metrics(read, "A", TODAY)["issues_completed"] == 1
    assert slice_metrics(read, "A", tomorrow)["issues_completed"] == 0


def test_in_progress_includes_updates_at_the_window_start():
    read = LinearRead(issues=[
        {"assignee": {"name": "A"}, "state": {"type": "started"}, "updatedAt": at.isoformat()}
        for at in (MIDNIGHT - HOUR, MIDNIGHT)
    ])

    assert readings(read, "A", TODAY)["issues_in_progress"] == 1
