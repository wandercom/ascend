"""Rework per 100 distinct original commits (ANALYSIS_STANDARD.md §10.2)."""

from __future__ import annotations

import inspect
import re
from datetime import datetime, timedelta

import pytest

from ascend.sync_windows import Window

from .sync_watermark_support import HOUR
from .test_review_window_credit import instant

PERIOD = Window(since=instant(1), until=instant(5) + HOUR)
SECOND = timedelta(seconds=1)


def _commit(
    number: int, author: str, at: datetime, *paths: str,
    repo: str = "blue", is_fix: bool = False,
) -> dict:
    # Distinct originals can share the entire displayed hash prefix.
    return {
        "commit_id": "a" * 39 + str(number),
        "author": author,
        "repo": repo,
        "paths": list(paths),
        "at": at,
        "is_fix": is_fix,
    }


def test_public_rework_helper() -> None:
    from ascend.analysis import commit_rework

    helpers = [
        fn
        for name, fn in inspect.getmembers(commit_rework, inspect.isfunction)
        if not name.startswith("_")
        and fn.__module__ == commit_rework.__name__
        and len(inspect.signature(fn).parameters) >= 3
    ]
    assert len(helpers) == 1, helpers
    assert helpers[0] is commit_rework.commit_rework_rate


def _measure(
    author: str, commits: list[dict], through: datetime | None = instant(21),
) -> dict:
    from ascend.analysis.commit_rework import commit_rework_rate

    result = commit_rework_rate(
        commits=commits,
        author=author,
        period_start=PERIOD.since,
        period_end=PERIOD.until,
        history_through=through,
    )
    assert {"numerator", "denominator", "rate", "gap"} <= result.keys(), result
    return result


def _assert_rate(result: dict, repaired: int, originals: int, rate: int) -> None:
    assert result["numerator"] == repaired
    assert result["denominator"] == originals
    assert result["rate"] == rate
    assert not result["gap"]


def _assert_follow_up_gap(result: dict, originals: int) -> None:
    assert result["denominator"] == originals
    assert result["rate"] is None
    gap = result["gap"]
    assert gap, result
    if isinstance(gap, str):
        assert re.search(r"follow|cover|history|14|incomplete", gap, re.I), result


def test_two_repaired_files_count_as_one_original() -> None:
    commits = [
        _commit(1, "Nila", instant(1), "wing.py", "tail.py"),
        _commit(2, "Nila", instant(1) + HOUR, "kite.py"),
        _commit(3, "Orin", instant(3), "wing.py", "tail.py", is_fix=True),
    ]
    _assert_rate(_measure("Nila", commits), 1, 2, 50)


def test_intervening_edit_does_not_hide_the_original() -> None:
    commits = [
        _commit(1, "Pavo", instant(1), "wing.py"),
        _commit(2, "Reni", instant(3), "wing.py"),
        _commit(3, "Sulo", instant(5), "wing.py", is_fix=True),
    ]
    _assert_rate(_measure("Pavo", commits), 1, 1, 100)


def test_each_original_has_its_own_fourteen_day_deadline() -> None:
    commits = [
        _commit(1, "Nila", instant(2), "wing.py"),
        _commit(2, "Nila", instant(3), "tail.py"),
        _commit(3, "Orin", instant(16), "wing.py", is_fix=True),
        _commit(4, "Sulo", instant(17) + SECOND, "tail.py", is_fix=True),
    ]
    _assert_rate(_measure("Nila", commits), 1, 2, 50)


def test_same_repair_is_in_time_for_only_the_later_original() -> None:
    commits = [
        _commit(1, "Pavo", instant(1), "wing.py"),
        _commit(2, "Pavo", instant(4), "wing.py"),
        _commit(3, "Sulo", instant(18), "wing.py", is_fix=True),
    ]
    _assert_rate(_measure("Pavo", commits), 1, 2, 50)


@pytest.mark.parametrize("change", [
    pytest.param(_commit(2, "Miri", instant(7), "src/wing.py", is_fix=True), id="self"),
    pytest.param(
        _commit(2, "Orin", instant(3), "src/wing.py", repo="amber", is_fix=True),
        id="different-repository",
    ),
    pytest.param(_commit(2, "Orin", instant(3), "lib/wing.py", is_fix=True), id="other-path"),
    pytest.param(_commit(2, "Orin", instant(3), "src/wing.py"), id="ordinary-edit"),
    pytest.param(_commit(2, "Orin", instant(1), "src/wing.py", is_fix=True), id="earlier"),
    pytest.param(
        _commit(2, "Orin", instant(16) + SECOND, "src/wing.py", is_fix=True),
        id="one-second-late",
    ),
])
def test_change_does_not_qualify_as_a_repair(change: dict) -> None:
    original = _commit(1, "Miri", instant(2), "src/wing.py")
    _assert_rate(_measure("Miri", [original, change]), 0, 1, 0)


@pytest.fixture
def late_repair() -> list[dict]:
    return [
        _commit(1, "Miri", instant(5), "wing.py"),
        _commit(2, "Orin", instant(9), "wing.py", is_fix=True),
    ]


def test_follow_up_continues_past_the_period_end(late_repair: list[dict]) -> None:
    _assert_rate(_measure("Miri", late_repair, through=instant(19) + SECOND), 1, 1, 100)


@pytest.mark.parametrize("through", [
    instant(12), instant(19) - SECOND, pytest.param(None, id="unknown-history"),
])
def test_observed_repair_does_not_close_a_follow_up_gap(
    late_repair: list[dict], through: datetime | None,
) -> None:
    _assert_follow_up_gap(_measure("Miri", late_repair, through=through), 1)


def test_one_incomplete_original_defers_the_entire_rate() -> None:
    commits = [
        _commit(1, "Nila", instant(1), "wing.py"),
        _commit(2, "Nila", instant(5), "tail.py"),
    ]
    _assert_follow_up_gap(_measure("Nila", commits, through=instant(16)), 2)


def test_coverage_is_required_only_for_the_authors_own_originals() -> None:
    commits = [
        _commit(1, "Nila", instant(1), "wing.py"),
        _commit(2, "Orin", instant(5), "tail.py"),
    ]
    _assert_rate(_measure("Nila", commits, through=instant(16)), 0, 1, 0)


def test_no_original_commits_in_the_period() -> None:
    commits = [
        _commit(1, "Nila", PERIOD.since - SECOND, "first.py"),
        _commit(2, "Orin", instant(2), "wing.py"),
        _commit(3, "Nila", PERIOD.until, "wing.py", is_fix=True),
    ]
    result = _measure("Nila", commits)
    assert result["denominator"] == 0
    assert result["rate"] is None


def test_empty_history_has_no_denominator() -> None:
    result = _measure("Nila", [])
    assert result["denominator"] == 0
    assert result["rate"] is None


def test_one_fix_can_repair_multiple_distinct_commits_on_the_same_path() -> None:
    first = _commit(1, "Nila", instant(1), "wing.py")
    commits = [
        first, first.copy(),
        _commit(2, "Nila", instant(1), "wing.py"),
        _commit(3, "Orin", instant(3), "wing.py", is_fix=True),
    ]
    _assert_rate(_measure("Nila", commits), 2, 2, 100)


def test_repeated_repairs_of_just_one_path_count_once() -> None:
    commits = [
        _commit(1, "Pavo", instant(1), "wing.py", "tail.py"),
        _commit(2, "Orin", instant(3), "tail.py", is_fix=True),
        _commit(3, "Reni", instant(4), "tail.py", is_fix=True),
    ]
    _assert_rate(_measure("Pavo", commits), 1, 1, 100)


def test_a_fix_is_itself_an_original_when_authored_in_the_period() -> None:
    # A history read can deliver the most recent commit first.
    commits = [
        _commit(5, "Orin", instant(9), "wing.py", is_fix=True),
        _commit(4, "Nila", instant(4), "wing.py", is_fix=True),
        _commit(3, "Nila", instant(3), "tail.py"),
        _commit(2, "Nila", instant(2), "kite.py"),
        _commit(1, "Nila", instant(1), "line.py"),
    ]
    _assert_rate(_measure("Nila", commits), 1, 4, 25)
