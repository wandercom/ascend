"""Offline Linear issue and reopening credit requires a whole assignee name."""

import re
from collections.abc import Callable
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from ascend.integrations import linear
from ascend.integrations.linear_window import (
    LinearRead,
    member_issues,
    read_linear,
    slice_metrics,
)
from ascend.sync_windows import Window
from tests.test_collectors import _issue_node
from tests.test_linear_window import page, transition

from .sync_watermark_support import DAY, HOUR

MIDNIGHT = datetime(2026, 6, 8, tzinfo=UTC)
TODAY = Window(since=MIDNIGHT, until=MIDNIGHT + DAY)
IssueReader = Callable[[dict, str], list[dict]]


def _fetch(issue: dict, member_name: str) -> list[dict]:
    with patch.object(linear, "_graphql", return_value=page([issue])):
        return linear.fetch_member_issues("fixture", "east", member_name, MIDNIGHT)


def _from_window(issue: dict, member_name: str) -> list[dict]:
    return member_issues(LinearRead(issues=[issue]), member_name)


@pytest.mark.parametrize("issues_for", [_fetch, _from_window])
class TestMemberIssues:
    def test_name_prefix_does_not_receive_the_issue(self, issues_for: IssueReader) -> None:
        issue = {"id": "1", "assignee": {"name": "Rivan", "displayName": "River"}}
        assert issues_for(issue, "Rivan") == [issue]
        assert issues_for(issue, "Riva") == []

    # "Olive" contains the contiguous fragment "liv" after lowercasing.
    @pytest.mark.parametrize("display_name", ["Silver", "Olive"])
    def test_liv_does_not_match_another_display_name(
        self, issues_for: IssueReader, display_name: str,
    ) -> None:
        issue = {"id": "1", "assignee": {"name": "Tero", "displayName": display_name}}
        assert issues_for(issue, display_name) == [issue]
        assert issues_for(issue, "Liv") == []

    @pytest.mark.parametrize("assignee", [
        None, {"name": "Daro Vale", "displayName": "Daro"},
    ], ids=["unassigned", "assigned"])
    @pytest.mark.parametrize("member_name", ["", " "], ids=["empty", "space"])
    def test_blank_member_never_matches(
        self, issues_for: IssueReader, assignee: dict | None, member_name: str,
    ) -> None:
        assert issues_for({"id": "1", "assignee": assignee}, member_name) == []

    @pytest.mark.parametrize("member_name", [" rIVan\t", "\tRiVER "])
    def test_whole_name_or_display_name_ignores_case_and_outer_whitespace(
        self, issues_for: IssueReader, member_name: str,
    ) -> None:
        issue = {"id": "1", "assignee": {"name": "  Rivan ", "displayName": " River  "}}
        assert issues_for(issue, member_name) == [issue]


def test_june_8_completion_belongs_to_the_full_name() -> None:
    read = LinearRead(issues=[{
        "assignee": {"name": "Neri Holt", "displayName": "Holt"},
        "state": {"type": "completed"},
        "completedAt": (MIDNIGHT + HOUR).isoformat(),
        "updatedAt": (MIDNIGHT + HOUR).isoformat(),
    }])

    assert slice_metrics(read, "Neri Holt", TODAY)["issues_completed"] == 1
    assert slice_metrics(read, "Neri", TODAY)["issues_completed"] == 0


def test_window_reopening_excludes_a_name_prefix() -> None:
    issue = _issue_node("Meran", [transition(MIDNIGHT + HOUR)])

    def fetch(key: str, query: str, variables: dict) -> dict:
        return page([issue]) if "assignee" in variables else page([])

    with patch.object(linear, "_graphql", fetch):
        read = read_linear("fixture", ["east"], ["Mera", "Meran"], MIDNIGHT)

    assert read.status == "complete"
    assert slice_metrics(read, "Meran", TODAY)["reopened"] == 1
    assert slice_metrics(read, "Mera", TODAY)["reopened"] == 0


def test_fixed_window_reopening_excludes_a_name_prefix() -> None:
    issue = _issue_node("Meran", [transition(MIDNIGHT + HOUR)])
    with patch.object(linear, "_graphql", return_value=page([issue])):
        assert linear.count_reopened("fixture", "east", "Meran", MIDNIGHT) == 1
        assert linear.count_reopened("fixture", "east", "Mera", MIDNIGHT) == 0


def test_fixed_window_history_declares_the_assignee_variable() -> None:
    def fetch(key: str, query: str, variables: dict) -> dict:
        header, body = query.split("{", 1)
        declared = dict(re.findall(r"\$(\w+)\s*:\s*(\w+)", header))
        used = set(re.findall(r"\$(\w+)", body))
        assert used <= declared.keys()
        assert "assignee" in used
        assert declared["assignee"] == "String"
        assert variables["assignee"] == "Vela"
        return page([_issue_node("Vela", [transition(MIDNIGHT + HOUR)])])

    with patch.object(linear, "_graphql", side_effect=fetch) as request:
        assert linear.count_reopened("fixture", "east", "Vela", MIDNIGHT) == 1
    request.assert_called_once()
