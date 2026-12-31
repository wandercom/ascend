"""Linear credits whole, nonblank assignee names and keeps the roster spelling."""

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
from ascend.integrations.linear_window import (
    LinearRead,
    member_issues,
    read_linear,
    slice_metrics,
)
from ascend.integrations.snapshot import take_snapshot
from ascend.sync_windows import Window
from tests.sync_watermark_support import DAY, HOUR, utc
from tests.test_linear_issue_history_pages import selection
from tests.test_linear_window import page, transition
from tests.test_snapshot_bounded_reopenings import _reopened
from tests.test_sync_watermark_daily import issue

START = datetime(2032, 4, 7, tzinfo=UTC)
NOON = START + 12 * HOUR
MEMBERS = [
    pytest.param("  tAVIN rEED  ", ["1"], id="name"),
    pytest.param("Tavin", [], id="name-fragment"),
    pytest.param("  mELORA", ["2"], id="display-name"),
    pytest.param("lor", [], id="display-fragment"),
    pytest.param("\tDAVO FEN\t", ["5"], id="surrounding-tabs"),
    pytest.param("Tavin  Reed", [], id="internal-spaces"),
    pytest.param("", [], id="empty"),
    pytest.param(" ", [], id="space"),
]


@pytest.fixture
def issues() -> list[dict]:
    return [
        {"id": "1", "assignee": {"name": "Tavin Reed"}},
        {"id": "2", "assignee": {"name": "Bero", "displayName": "Melora  "}},
        {"id": "3", "assignee": None},
        {"id": "4", "assignee": {"name": "", "displayName": " "}},
        {"id": "5", "assignee": {"name": "Davo Fen"}},
    ]


@pytest.mark.parametrize("member, expected", MEMBERS)
def test_fetch_member_issues_matches_whole_names(
    issues: list[dict], member: str, expected: list[str],
) -> None:
    with patch.object(linear, "_graphql", return_value=page(issues)):
        found = linear.fetch_member_issues("fixture", "Fern", member, START)
    assert [item["id"] for item in found] == expected
    assert getattr(found, "coverage_complete", None) is True


@pytest.mark.parametrize("member, expected", MEMBERS)
def test_member_issues_matches_whole_names(
    issues: list[dict], member: str, expected: list[str],
) -> None:
    found = member_issues(LinearRead(issues=issues), member)
    assert [item["id"] for item in found] == expected


@pytest.mark.parametrize("member, expected", [("Oren", 0), ("oren pell  ", 1)])
def test_completion_requires_the_whole_assignee_name(member: str, expected: int) -> None:
    item = issue(1, NOON, "Done", "task")
    item["assignee"] = {"name": "  Oren Pell"}
    window = Window(since=START, until=START + DAY)
    metrics = slice_metrics(LinearRead(issues=[item]), member, window)
    assert metrics["issues_completed"] == expected


def _candidate(item: dict, filters: str, variables: dict) -> bool:
    """Apply the variable-bound comparisons in Linear's issue filter."""
    tokens = iter(re.findall(r"\$\w+|\w+|[{}\[\]]", filters + "}"))

    def matches(value: Any) -> bool:
        # Adjacent fields must all match. An or list can appear on the issue or assignee.
        checks = []
        for field in tokens:
            if field == "}":
                return all(checks)
            operand = next(tokens)
            if field == "or":
                assert operand == "["
                alternatives = []
                for opening in tokens:
                    if opening == "]":
                        break
                    assert opening == "{"
                    alternatives.append(matches(value))
                checks.append(any(alternatives))
            elif operand == "{":
                checks.append(matches((value or {}).get(field)))
            else:
                assert operand.startswith("$")
                bound = variables[operand[1:]]
                if field == "eq":
                    checks.append(value == bound)
                elif field == "gte":
                    checks.append(datetime.fromisoformat(value) >= utc(bound))
                else:
                    assert field == "containsIgnoreCase"
                    checks.append(value is not None and bound.lower() in value.lower())
        raise AssertionError(filters)

    return matches({"team": {"id": "Fern"}, **item})


def _serve(
    monkeypatch: pytest.MonkeyPatch, *items: dict, history_ids: list[str] | None = None,
) -> list[str]:
    """Apply the query to each issue and record the assignee sent for each history search."""
    requests: list[str] = []

    def graphql(api_key: str, query: str, variables: dict, **options: int) -> dict:
        header, body = query.split("{", 1)
        declared = set(re.findall(r"\$(\w+)\s*:", header))
        used = set(re.findall(r"\$(\w+)", body))
        assert used <= declared, f"undeclared variables {used - declared}"
        assert variables["teamId"] == "Fern"
        filters = selection(body, r"filter\s*:")
        candidates = [item for item in items if _candidate(item, filters, variables)]
        if "history" not in body:
            return page([{k: v for k, v in item.items() if k != "history"} for item in candidates])

        requests.append(variables["assignee"])
        assert re.search(r"\$assignee\b", filters)
        fields = re.findall(r"\w+", selection(body, "assignee"))
        nodes = []
        for item in candidates:
            if history_ids is not None:
                history_ids.append(item["identifier"])
            assignee = {k: v for k, v in item["assignee"].items() if k in fields}
            nodes.append(dict(item, assignee=assignee))
        return page(nodes)

    monkeypatch.setattr(linear, "_graphql", graphql)
    return requests


@pytest.mark.parametrize("reader", [read_linear, read_linear_for_sync])
def test_history_does_not_credit_a_name_fragment(
    monkeypatch: pytest.MonkeyPatch, reader: Callable[..., LinearRead],
) -> None:
    item = _reopened(1, NOON)
    item["assignee"] = {"name": "Meran"}
    requests = _serve(monkeypatch, item)
    read = reader("fixture", ["Fern"], ["Mera"], START)
    assert read.status == "complete"
    assert requests == ["Mera"]
    assert read.reopens == {"Mera": []}


@pytest.mark.parametrize("reader", [read_linear, read_linear_for_sync])
@pytest.mark.parametrize("member, sent", [("  Tavin Reed  ", "Tavin Reed"), ("  lUMI  ", "lUMI")])
def test_history_search_trims_only_the_query_name(
    monkeypatch: pytest.MonkeyPatch, reader: Callable[..., LinearRead], member: str, sent: str,
) -> None:
    item = _reopened(1, NOON)
    item["assignee"] = {"name": "Tavin Reed", "displayName": "Lumi"}
    requests = _serve(monkeypatch, item)
    read = reader("fixture", ["Fern"], [member], START)
    assert read.status == "complete"
    assert requests == [sent]
    assert read.reopens == {member: [NOON]}


@pytest.mark.parametrize("reader", [read_linear, read_linear_for_sync])
@pytest.mark.parametrize("field", ["name", "displayName"])
@pytest.mark.parametrize("assigned, member, expected", [
    ("Straße", "STRASSE", 0),
    ("STRASSE", "Straße", 0),
    ("Straße", "STRAẞE", 1),
    ("STRASSE", "strasse", 1),
])
def test_completions_and_reopenings_use_the_same_case_comparison(
    monkeypatch: pytest.MonkeyPatch, reader: Callable[..., LinearRead],
    field: str, assigned: str, member: str, expected: int,
) -> None:
    item = issue(1, NOON, "Done", "task")
    item["assignee"] = {field: assigned}
    if field == "displayName":
        # A name fragment can bring the issue into the history response either way.
        item["assignee"]["name"] = f"{member} Vale"
    item["history"]["nodes"] = [
        transition(NOON - HOUR), transition(NOON, "started", "completed"),
    ]
    requests = _serve(monkeypatch, item)
    read = reader("fixture", ["Fern"], [member], START)
    assert read.status == "complete"
    assert requests == [member]
    metrics = slice_metrics(read, member, Window(since=START, until=START + DAY))
    assert (metrics["issues_completed"], metrics["reopened"]) == (expected, expected)


@pytest.fixture
def history_ids() -> list[str]:
    return []


@pytest.fixture
def history_requests(monkeypatch: pytest.MonkeyPatch, history_ids: list[str]) -> list[str]:
    item = _reopened(
        1, START + 9 * HOUR,
        transition(NOON, "started", "completed"),
        transition(START + 15 * HOUR),
    )
    item["assignee"] = {"name": "Nuro", "displayName": "Vela"}
    other = dict(_reopened(2, NOON), team={"id": "Mist"}, assignee=item["assignee"])
    older = dict(_reopened(3, START - HOUR), assignee=item["assignee"])
    return _serve(monkeypatch, item, other, older, history_ids=history_ids)


@pytest.mark.parametrize("reader", [read_linear, read_linear_for_sync])
def test_blank_members_keep_their_keys_without_searching_history(
    reader: Callable[..., LinearRead], history_requests: list[str],
) -> None:
    read = reader("fixture", ["Fern"], ["", " ", " \t\u2003", "  vELA  "], START)
    assert read.status == "complete"
    assert history_requests == ["vELA"]
    assert read.reopens == {
        "": [], " ": [], " \t\u2003": [], "  vELA  ": [START + 9 * HOUR, START + 15 * HOUR],
    }


@pytest.mark.parametrize("reader", [read_linear, read_linear_for_sync])
def test_blank_member_still_requires_complete_team_coverage(
    reader: Callable[..., LinearRead],
) -> None:
    with patch.object(linear, "_graphql", return_value=None) as fetch:
        read = reader("fixture", ["Fern"], [" "], START)
    assert read.status == "failed"
    fetch.assert_called_once()
    assert "assignee" not in fetch.call_args.args[2]


@pytest.mark.parametrize("reader", [read_linear, read_linear_for_sync])
def test_history_only_returns_recent_issues_from_the_requested_team(
    reader: Callable[..., LinearRead], history_requests: list[str], history_ids: list[str],
) -> None:
    read = reader("fixture", ["Fern"], ["Nuro"], START)
    assert read.status == "complete"
    assert history_requests == ["Nuro"]
    assert [item["identifier"] for item in read.issues] == ["ORB-1"]
    assert history_ids == ["ORB-1"]
    assert read.reopens == {"Nuro": [START + 9 * HOUR, START + 15 * HOUR]}


@pytest.mark.parametrize("member", ["", " \t\u2003"])
def test_count_reopened_skips_blank_history_searches(
    history_requests: list[str], member: str,
) -> None:
    assert linear.count_reopened("fixture", "Fern", member, START) == 0
    assert history_requests == []


@pytest.mark.parametrize("member, expected", [("  vELA  ", 1), ("Nuro", 1), ("Vel", 0)])
def test_count_reopened_counts_the_matching_issue_once(
    history_requests: list[str], member: str, expected: int,
) -> None:
    count = linear.count_reopened("fixture", "Fern", member, START)
    assert history_requests == [member.strip()]
    assert count == expected


def _assert_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, member: str, expected: int,
) -> None:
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
    assert result["member_name"] == member
    assert result["metrics"]["reopened"] == expected
    assert json.loads(row["metrics"])["reopened"] == expected


@pytest.mark.parametrize("member, expected", [("  vELA  ", 2), ("Nuro", 2), ("Vel", 0)])
def test_snapshot_stores_each_matching_transition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, history_requests: list[str],
    history_ids: list[str], member: str, expected: int,
) -> None:
    _assert_snapshot(tmp_path, monkeypatch, member, expected)
    assert history_requests == [member.strip()]
    # A stale issue would also be excluded by the local transition window.
    assert history_ids == ["ORB-1"]


@pytest.mark.parametrize("member", ["", " \t\u2003"])
def test_snapshot_skips_blank_history_searches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, history_requests: list[str], member: str,
) -> None:
    _assert_snapshot(tmp_path, monkeypatch, member, 0)
    assert history_requests == []
