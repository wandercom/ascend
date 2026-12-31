"""Linear credits issues and reopenings only to whole, nonblank roster names."""

import json
import re
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ascend.config import AscendConfig
from ascend.db import get_connection, init_db
from ascend.integrations import linear
from ascend.integrations.linear_history import read_linear_for_sync
from ascend.integrations.linear_window import LinearRead, member_issues, read_linear, slice_metrics
from ascend.integrations.snapshot import take_snapshot
from ascend.sync_windows import Window
from tests.sync_watermark_support import DAY, HOUR, utc
from tests.test_linear_issue_history_pages import selection
from tests.test_linear_window import page, transition
from tests.test_snapshot_bounded_reopenings import _reopened
from tests.test_sync_watermark_daily import issue

START = datetime(2031, 6, 8, tzinfo=UTC)
NOON = START + 12 * HOUR
WINDOW = Window(since=START, until=START + DAY)


def _fetch(issues: list[dict], member: str) -> list[dict]:
    with patch.object(linear, "_graphql", return_value=page(issues)):
        result = linear.fetch_member_issues("fixture", "Fern", member, START)
    assert getattr(result, "coverage_complete", None) is True
    return result


def _window(issues: list[dict], member: str) -> list[dict]:
    return member_issues(LinearRead(issues=issues), member)


@pytest.mark.parametrize("name, member, expected", [
    ("Rivan", "  rIVAN  ", 1),
    ("Rivan", "Riva", 0),
    ("  Rivan  ", "RIVAN", 1),
])
def test_fetch_member_issues_requires_the_whole_name(
    name: str, member: str, expected: int,
) -> None:
    item = {"assignee": {"name": name, "displayName": "River"}}
    assert len(_fetch([item], member)) == expected


def test_failed_next_page_keeps_only_exact_matches_and_marks_coverage_incomplete() -> None:
    assigned = {"assignee": {"name": "Rivan"}}
    first = page([assigned, {"assignee": {"name": "Rivan Vale"}}], "amber")
    pages = {None: first, "amber": None}

    def graphql(api_key: str, query: str, variables: dict, **options: int) -> dict | None:
        return pages.pop(variables.get("cursor"))

    with patch.object(linear, "_graphql", graphql):
        result = linear.fetch_member_issues("fixture", "Fern", "Rivan", START)
    assert not pages
    assert result == [assigned]
    assert getattr(result, "coverage_complete", None) is False


@pytest.mark.parametrize("member, expected", [("OLIVE", 1), ("Liv", 0)])
def test_member_issues_requires_the_whole_display_name(member: str, expected: int) -> None:
    item = {"assignee": {"name": "Tero", "displayName": "  Olive  "}}
    assert len(_window([item], member)) == expected


@pytest.mark.parametrize("reader", [_fetch, _window], ids=["fetch_member_issues", "member_issues"])
@pytest.mark.parametrize(
    "member, expected", [("", []), (" ", []), ("Daro Vale", ["2"])],
    ids=["empty", "space", "assigned"],
)
def test_unassigned_issues_and_blank_members_never_match(
    reader: Callable[..., list[dict]], member: str, expected: list[str],
) -> None:
    items = [{"id": "1", "assignee": None}, {"id": "2", "assignee": {"name": "Daro Vale"}}]
    assert [item["id"] for item in reader(items, member)] == expected


@pytest.mark.parametrize("member, expected", [("Neri", 0), ("Neri Holt", 1)])
def test_completion_without_a_display_name(member: str, expected: int) -> None:
    done = issue(1, NOON, "Done", "task")
    done["assignee"] = {"name": "Neri Holt"}
    read = LinearRead(issues=[done])
    assert slice_metrics(read, member, WINDOW)["issues_completed"] == expected


def _matches_filter(item: dict, query: str, variables: dict) -> bool:
    """Apply the query's nested filters, including OR at issue or assignee level."""
    filters = selection(query, r"filter\s*:")
    tokens = iter(re.findall(r"\$?\w+|[{}\[\]]", filters))

    def matches(value: Any) -> bool:
        # Consume every branch before combining results so the next field stays in scope.
        checks = []
        for field in tokens:
            if field == "}":
                break
            argument = next(tokens)
            if argument == "{":
                checks.append(matches(value.get(field)))
            elif field == "or":
                assert argument == "["
                choices = []
                while next(tokens) == "{":
                    choices.append(matches(value))
                checks.append(any(choices))
            else:
                assert argument.startswith("$")
                target = variables[argument[1:]]
                if field == "eq":
                    checks.append(value == target)
                elif field == "gte":
                    checks.append(utc(value) >= utc(target))
                else:
                    assert field == "containsIgnoreCase"
                    checks.append(target.casefold() in (value or "").casefold())
        return all(checks)

    return matches(dict(item, team={"id": "Fern"}))


def _serve(monkeypatch: pytest.MonkeyPatch, item: dict) -> list[str]:
    """Record history searches and return only candidates Linear would send."""
    searches: list[str] = []

    def graphql(api_key: str, query: str, variables: dict, **options: int) -> dict:
        header, body = query.split("{", 1)
        declared = dict(re.findall(r"\$(\w+)\s*:\s*(\w+)", header))
        used = set(re.findall(r"\$(\w+)", body))
        assert used <= declared.keys()
        assert set(variables) <= used
        if "history" in body:
            assert declared["assignee"] == "String"
            searches.append(variables["assignee"])
        if not _matches_filter(item, query, variables):
            return page([])
        node = item.copy()
        if "history" not in body:
            del node["history"]
        elif "pageInfo" in selection(query, "history"):
            node["history"] = page(item["history"]["nodes"])["issues"]
        fields = re.findall(r"\w+", selection(query, "assignee"))
        node["assignee"] = {k: v for k, v in item["assignee"].items() if k in fields}
        return page([node])

    monkeypatch.setattr(linear, "_graphql", graphql)
    return searches


@pytest.mark.parametrize("reader", [read_linear, read_linear_for_sync])
def test_history_candidate_with_a_longer_name_is_not_credited(
    monkeypatch: pytest.MonkeyPatch, reader: Callable[..., LinearRead],
) -> None:
    item = dict(_reopened(1, NOON), assignee={"name": "Meran"})
    searches = _serve(monkeypatch, item)
    read = reader("fixture", ["Fern"], ["Mera"], START)
    assert read.status == "complete"
    assert searches == ["Mera"]
    assert read.reopens["Mera"] == []


@pytest.mark.parametrize("reader", [read_linear, read_linear_for_sync])
@pytest.mark.parametrize("member", ["  Rivan  ", "  rIVER  "])
def test_history_search_trims_either_name_but_keeps_the_roster_key(
    monkeypatch: pytest.MonkeyPatch, reader: Callable[..., LinearRead], member: str,
) -> None:
    item = dict(_reopened(1, NOON), assignee={"name": "Rivan", "displayName": "River"})
    searches = _serve(monkeypatch, item)
    read = reader("fixture", ["Fern"], [member], START)
    assert read.status == "complete"
    assert searches == [member.strip()]
    assert read.reopens[member] == [NOON]


@pytest.fixture
def twice_reopened() -> dict:
    item = _reopened(
        1, START + 9 * HOUR,
        transition(NOON, "started", "completed"),
        transition(START + 15 * HOUR),
    )
    item["assignee"] = {"name": "Iro", "displayName": "Vela"}
    return item


@pytest.mark.parametrize("member, expected", [("Iro", 1), ("  Vela  ", 1), ("Vel", 0)])
def test_count_reopened_counts_issues(
    monkeypatch: pytest.MonkeyPatch, twice_reopened: dict, member: str, expected: int,
) -> None:
    searches = _serve(monkeypatch, twice_reopened)
    count = linear.count_reopened("fixture", "Fern", member, START)
    assert searches == [member.strip()]
    assert count == expected


@pytest.mark.parametrize("member, expected", [("  Iro  ", 2), ("  Vela  ", 2), ("Vel", 0)])
def test_bounded_snapshot_stores_reopening_transitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, twice_reopened: dict,
    member: str, expected: int,
) -> None:
    searches = _serve(monkeypatch, twice_reopened)
    config = AscendConfig(linear_team_ids=["Fern"], linear_api_key_env="ASCEND_TEST_LINEAR")
    monkeypatch.setenv(config.linear_api_key_env, "fixture")
    path = tmp_path / "snapshot.db"
    day = START.date().isoformat()
    with closing(init_db(path)) as conn:
        conn.execute("INSERT INTO members (id, name) VALUES (1, ?)", (member,))
        result = take_snapshot(
            1, member, None, conn, config, since=START, until=START + DAY, date_str=day,
        )
    with closing(get_connection(path)) as reader:
        row, = reader.execute(
            "SELECT metrics FROM performance_snapshots WHERE member_id = 1 AND date = ?",
            (day,),
        )
    assert result["errors"] == []
    assert searches == [member.strip()]
    assert result["metrics"]["reopened"] == expected
    assert json.loads(row["metrics"])["reopened"] == expected
