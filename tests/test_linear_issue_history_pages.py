"""Each Linear issue has its own paginated history of state transitions."""

import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from ascend.integrations import linear
from ascend.integrations.linear_history import read_linear_for_sync
from tests.test_linear_window import history, page, transition

from .sync_watermark_support import HOUR

START = datetime(2026, 5, 4, tzinfo=UTC)
COMPLETION = transition(START + 8 * HOUR, "started", "completed")


def issue(number: int, *events: dict, cursor: str | None = None) -> dict:
    node = history(f"issue-{number}", *events)
    node["identifier"] = f"FIN-{number}"
    node["history"]["pageInfo"] = {"hasNextPage": cursor is not None, "endCursor": cursor}
    return node


def selection(query: str, field: str) -> str:
    """Look inside the named field, excluding the enclosing connection's pageInfo."""
    start = re.search(rf"\b{field}\s*(?:\([^)]*\))?\s*\{{", query)
    assert start, query
    depth = 1
    for index in range(start.end(), len(query)):
        if query[index] == "{":
            depth += 1
        elif query[index] == "}":
            depth -= 1
            if depth == 0:
                return query[start.end():index]
    raise AssertionError(query)


@contextmanager
def serve(
    pages: Mapping[str | None, dict], continuations: Mapping[tuple[str, str], dict | None],
) -> Iterator[None]:
    """Route issue lists and individual histories independently of request order."""
    recent = [
        {key: node[key] for key in ("id", "identifier", "assignee")}
        for reply in pages.values() for node in reply["issues"]["nodes"]
    ]
    issue_pages = dict(pages)
    history_pages = dict(continuations)
    queries: list[str] = []

    def graphql(api_key: str, query: str, variables: dict, **options: int) -> dict | None:
        if "history" not in query:
            return page(recent)
        queries.append(query)
        after = re.search(r"\bhistory\s*\([^)]*\bafter\s*:\s*\$(\w+)", query)
        cursor = variables.get(after[1]) if after else None
        if cursor is None:
            assert re.search(r"\bid\b", selection(query, "nodes"))
            return issue_pages.pop(variables.get("cursor"))

        # Use the query's bindings for both a single issue and an ID-filtered list.
        body = query.split("{", 1)[1].strip()
        target = re.search(r"\bid\s*:\s*(?:\{\s*eq\s*:\s*)?\$(\w+)", body)
        assert target, query
        node = history_pages.pop((variables[target[1]], cursor))
        if node is None:
            return None
        field = body.split("(", 1)[0].strip()
        return page([node]) if field == "issues" else {field: node}

    with patch.object(linear, "_graphql", graphql):
        yield
    assert not issue_pages
    assert not history_pages
    for query in queries:
        fields = selection(query, "history")
        info = selection(fields, "pageInfo")
        assert "hasNextPage" in info and "endCursor" in info
        nodes = selection(fields, "nodes")
        assert "createdAt" in nodes
        assert "type" in selection(nodes, "fromState")
        assert "type" in selection(nodes, "toState")


def test_only_issue_on_final_issue_page_has_a_later_reopening() -> None:
    at = START + 10 * HOUR
    three = issue(3, COMPLETION, cursor="amber")
    pages = {None: page([issue(2, COMPLETION)], "amber"), "amber": page([three])}
    with serve(pages, {(three["id"], "amber"): issue(3, transition(at))}):
        read = read_linear_for_sync("fixture", ["Fern"], ["A"], START)
        assert read.status == "complete"
        assert read.reopens["A"] == [at]


def test_two_issues_can_share_a_cursor_and_reopen_at_the_same_instant() -> None:
    at = START + 11 * HOUR
    four = issue(4, COMPLETION, cursor="amber")
    five = issue(5, COMPLETION, cursor="amber")
    pages = {None: page([four, five], "violet"), "violet": page([issue(2, COMPLETION)])}
    continuations = {
        (four["id"], "amber"): issue(4, transition(at)),
        (five["id"], "amber"): issue(5, transition(at)),
    }
    with serve(pages, continuations):
        read = read_linear_for_sync("fixture", ["Fern"], ["A"], START)
        assert read.status == "complete"
        assert read.reopens["A"] == [at, at]


@pytest.mark.parametrize("overlap", [True, False], ids=["overlap", "distinct"])
def test_history_pages_count_each_instant_once_per_issue(overlap: bool) -> None:
    early, late = START + 9 * HOUR, START + 15 * HOUR
    six = issue(6, transition(early), cursor="amber")
    # The same UTC instant can be written with either +00:00 or Z.
    repeated = [dict(transition(early), createdAt="2026-05-04T09:00:00Z")] if overlap else []
    completion = transition(START + 12 * HOUR, "started", "completed")
    last = issue(6, *repeated, completion, transition(late))
    with serve({None: page([six])}, {(six["id"], "amber"): last}):
        read = read_linear_for_sync("fixture", ["Fern"], ["A"], START)
        assert read.status == "complete"
        assert read.reopens["A"] == [early, late]


def test_only_reopening_is_on_the_third_history_page() -> None:
    at = START + 16 * HOUR
    seven = issue(7, transition(START, "unstarted", "started"), cursor="amber")
    last = issue(7, transition(at))
    last["history"]["pageInfo"]["endCursor"] = "blue"
    continuations = {
        (seven["id"], "amber"): issue(7, COMPLETION, cursor="violet"),
        (seven["id"], "violet"): last,
    }
    with serve({None: page([seven])}, continuations):
        read = read_linear_for_sync("fixture", ["Fern"], ["A"], START)
        assert read.status == "complete"
        assert read.reopens["A"] == [at]


def test_failed_continuation_fails_the_read_and_identifies_the_issue_history() -> None:
    eight = issue(8, transition(START + 9 * HOUR), cursor="amber")
    with serve({None: page([eight])}, {(eight["id"], "amber"): None}):
        read = read_linear_for_sync("fixture", ["Fern"], ["A"], START)
        assert read.status == "failed"
        assert read.reason and "history" in read.reason.lower()
        assert eight["identifier"] in read.reason or eight["id"] in read.reason
