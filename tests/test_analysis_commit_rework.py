"""Rework per 100 distinct original commits (ANALYSIS_STANDARD.md §10.2)."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import datetime, timedelta

import pytest

from ascend.analysis.commit_rework import commit_rework_rate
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
    # A one-shot history can supply the name-to-handle link after the fix.
    original = _commit(1, "Miri Lane", instant(2), "wing.py")
    original["handle"] = " M-Lane "
    repair = _commit(2, " miri LANE ", instant(3), "wing.py", is_fix=True)
    result = commit_rework_rate(
        iter([repair, original]), " MIRI Lane ", PERIOD.since, PERIOD.until, instant(21),
    )
    _assert_rate(result, 0, 2, 0)


def test_history_can_reuse_a_record_between_yields() -> None:
    def history() -> Iterator[dict]:
        record = _commit(1, "Miri Lane", instant(2), "wing.py")
        record["handle"] = "m-lane"
        yield record
        record.clear()
        record.update(_commit(2, "Orin", instant(7), "wing.py", is_fix=True))
        yield record

    result = commit_rework_rate(history(), "m-lane", PERIOD.since, PERIOD.until, instant(21))
    _assert_rate(result, 1, 1, 100)


def test_history_can_reuse_a_file_list_between_yields() -> None:
    def history() -> Iterator[dict]:
        files = [["wing.py", 1, 0]]
        original = _commit(1, "Miri Lane", instant(2))
        original["handle"] = "m-lane"
        original["paths"] = files
        yield original
        files[0][0] = "tail.py"
        repair = _commit(2, "Orin", instant(7), is_fix=True)
        repair["paths"] = files
        yield repair

    result = commit_rework_rate(history(), "m-lane", PERIOD.since, PERIOD.until, instant(21))
    _assert_rate(result, 0, 1, 0)


def _measure(
    author: str, commits: list[dict], through: datetime | None = instant(21),
) -> dict:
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


@pytest.mark.parametrize("fixer,repaired,rate", [
    pytest.param("Miri Lane", 0, 0, id="self"),
    pytest.param("Orin", 1, 100, id="other"),
])
def test_repair_by_display_name_after_a_resolved_original(
    fixer: str, repaired: int, rate: int,
) -> None:
    original = _commit(1, "Miri Lane", instant(2), "wing.py")
    original["handle"] = "m-lane"
    repair = _commit(2, fixer, instant(7), "wing.py", is_fix=True)
    _assert_rate(_measure("m-lane", [original, repair]), repaired, 1, rate)


@pytest.mark.parametrize("handle", [None, "", "  "])
def test_a_later_handle_identifies_the_name_only_original(handle: str | None) -> None:
    original = _commit(1, "Miri Lane", instant(2), "wing.py")
    original["handle"] = handle
    repair = _commit(2, " MIRI lane ", instant(7), "wing.py", is_fix=True)
    repair["handle"] = "m-lane"
    _assert_rate(_measure(" M-LANE ", [original, repair]), 0, 1, 0)


@pytest.mark.parametrize("name", ["Miri Lane", " M-LANE "])
def test_distinct_handles_take_precedence_over_a_matching_name(name: str) -> None:
    original = _commit(1, "Miri Lane", instant(2), "wing.py")
    original["handle"] = "m-lane"
    repair = _commit(2, name, instant(7), "wing.py", is_fix=True)
    repair["handle"] = "other-lane"
    _assert_rate(_measure("m-lane", [original, repair]), 1, 1, 100)


@pytest.mark.parametrize("name,other_handle", [
    ("Miri Lane", "other-lane"),
    ("Miri", "miri"),
])
def test_a_shared_display_name_cannot_identify_a_fixer(name: str, other_handle: str) -> None:
    original = _commit(1, name, instant(2), "wing.py")
    original["handle"] = "m-lane"
    other = _commit(2, name.upper(), instant(3), "tail.py")
    other["handle"] = other_handle
    repair = _commit(3, name, instant(7), "wing.py", is_fix=True)
    for commits in ([original, other, repair], [repair, other, original]):
        _assert_rate(_measure("m-lane", commits), 0, 1, 0)
        _assert_rate(_measure(other_handle, commits), 0, 1, 0)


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
    result = _measure("Miri", late_repair, through=through)
    _assert_follow_up_gap(result, 1)
    assert result["numerator"] == 1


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
