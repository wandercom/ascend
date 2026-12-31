"""Full-roster comparisons and explicit gaps (ANALYSIS_STANDARD.md §0, §1.D, §5)."""

from __future__ import annotations

import inspect
import re
from dataclasses import asdict, is_dataclass
from importlib import import_module

import pytest


def _profile(
    member_id: int,
    name: str,
    title: str = "Senior Engineer",
    *,
    level: str = "senior",
    status: str = "active",
    tenure_weeks: float = 52.0,
) -> dict:
    return {
        "member_id": member_id,
        "name": name,
        "title": title,
        "status": status,
        "level": level,
        "tenure_weeks": tenure_weeks,
        "criticality": "standard",
    }


@pytest.fixture
def roster() -> list[dict]:
    return [
        _profile(11, "Sori", tenure_weeks=30.0),
        _profile(12, "Mavi"),
        _profile(13, "Tavi", tenure_weeks=80.0),
    ]


@pytest.fixture
def reviews() -> dict[int, int]:
    return {11: 0, 12: 2, 13: 4}


@pytest.fixture
def excluded() -> list[dict]:
    return [
        _profile(14, "Neri", "Engineering Manager", level="unknown"),
        _profile(15, "Luma", "Product Manager", level="unknown"),
        _profile(16, "Vela", "QA Engineer", level="unknown"),
        _profile(17, "Runi", "Engineering Intern", level="intern"),
        _profile(18, "Kavi", status="departed"),
    ]


def _compare(profiles: list[dict], values: dict, visible: set[int] | None = None):
    """Call the standalone comparison using its declared parameter names."""
    module = import_module("ascend.analysis.peer_comparison")
    helpers = [
        fn
        for name, fn in inspect.getmembers(module, inspect.isfunction)
        if not name.startswith("_")
        and fn.__module__ == module.__name__
        and len(inspect.signature(fn).parameters) == 3
    ]
    assert len(helpers) == 1, helpers
    compare = helpers[0]
    members, measurements, selection = inspect.signature(compare).parameters
    inputs = {members: profiles, measurements: values}
    if visible is not None:
        inputs[selection] = visible
    result = compare(**inputs)
    return asdict(result) if is_dataclass(result) else result


def _by_id(result, field: str = "cohort_n") -> dict[int, dict]:
    """Identify comparisons and exclusions by their row fields."""
    groups = result.values() if isinstance(result, dict) else result
    matches = [
        group
        for group in groups
        if isinstance(group, (list, tuple))
        and any(isinstance(row, dict) and field in row for row in group)
    ]
    assert len(matches) == 1, result
    rows = matches[0]
    by_id = {row["member_id"]: row for row in rows}
    assert len(by_id) == len(rows), "Repeated member ID in comparison output"
    return by_id


def _assert_gap(row: dict, pattern: str) -> None:
    assert row["z_score"] is None
    assert any(
        re.search(pattern, text.replace("_", " "), re.I)
        for text in row.values()
        if isinstance(text, str)
    ), row


@pytest.mark.parametrize("member_id,count,score", [(13, 4, 1.22), (11, 0, -1.22)])
def test_selection_preserves_full_cohort(
    roster, reviews, member_id, count, score,
) -> None:
    rows = _by_id(_compare(roster, reviews, {member_id}))

    assert set(rows) == {member_id}
    row = rows[member_id]
    assert row["value"] == count
    assert row["cohort_n"] == 3
    # Mean 2 and population SD sqrt(8/3), shown to two decimal places.
    assert round(row["z_score"], 2) == score


def test_exclusions_leave_cohort_unchanged(roster, reviews, excluded) -> None:
    reviews.update({member["member_id"]: 80 for member in excluded})
    result = _compare(roster + excluded, reviews)

    rows = _by_id(result)
    assert set(rows) == {11, 12, 13}
    for member_id, count, score in [(11, 0, -1.22), (12, 2, 0.0), (13, 4, 1.22)]:
        assert rows[member_id]["value"] == count
        assert rows[member_id]["cohort_n"] == 3
        assert round(rows[member_id]["z_score"], 2) == score
    reasons = _by_id(result, "reason")
    assert set(reasons) == {14, 15, 16, 17, 18}
    for row in reasons.values():
        assert isinstance(row["reason"], str) and row["reason"].strip()


@pytest.mark.parametrize("member_id", [14, 15, 16, 17, 18])
def test_each_exclusion_has_a_reason(roster, reviews, excluded, member_id) -> None:
    member = next(m for m in excluded if m["member_id"] == member_id)
    reviews[member_id] = 80
    result = _compare(roster + [member], reviews)

    reasons = _by_id(result, "reason")
    assert set(reasons) == {member_id}
    assert set(_by_id(result)) == {11, 12, 13}
    reason = reasons[member_id]["reason"]
    assert isinstance(reason, str) and reason.strip()


def test_only_measured_values_contribute_to_standing(roster) -> None:
    rows = _by_id(_compare(roster, {11: 0, 13: 4}))

    for member_id, count, score in [(11, 0, -1.0), (13, 4, 1.0)]:
        row = rows[member_id]
        assert row["value"] == count
        assert row["cohort_n"] == 2
        assert row["z_score"] == score


def test_missing_measurement_is_named(roster) -> None:
    rows = _by_id(_compare(roster, {11: 0, 13: 4}))

    assert set(rows) == {11, 12, 13}
    assert rows[12]["value"] is None
    _assert_gap(rows[12], r"missing|unmeasured|not measured|no (measurement|value)")


def test_critical_system_has_no_comparable_peers(roster, reviews) -> None:
    roster[2]["criticality"] = "critical"
    rows = _by_id(_compare(roster, reviews, {13}))

    assert set(rows) == {13}
    assert rows[13]["value"] == 4
    assert rows[13]["cohort_n"] == 1
    _assert_gap(
        rows[13],
        r"(no |insufficient|lack|too few|without|not enough).*(peer|compar|cohort)"
        r"|thin cohort|singleton",
    )


@pytest.mark.parametrize(
    "other",
    [
        _profile(19, "Tuli", "Staff Engineer", level="staff"),
        _profile(20, "Davi", tenure_weeks=4.0),
    ],
    ids=["different-level", "ramping"],
)
def test_other_cohorts_do_not_affect_standing(roster, reviews, other) -> None:
    reviews[other["member_id"]] = 80
    rows = _by_id(_compare(roster + [other], reviews, {13}))

    assert set(rows) == {13}
    assert rows[13]["cohort_n"] == 3
    assert round(rows[13]["z_score"], 2) == 1.22


def test_identical_names_stay_separate() -> None:
    profiles = [_profile(21, "Vemi"), _profile(22, "Vemi")]
    # The values arrive in a different order from the roster.
    rows = _by_id(_compare(profiles, {22: 5, 21: 1}))

    assert {mid: row["value"] for mid, row in rows.items()} == {21: 1, 22: 5}
    assert rows[21]["z_score"] == -1.0
    assert rows[22]["z_score"] == 1.0


def test_selection_distinguishes_identical_names() -> None:
    profiles = [_profile(21, "Vemi"), _profile(22, "Vemi")]
    rows = _by_id(_compare(profiles, {21: 1, 22: 5}, {22}))

    assert set(rows) == {22}
    assert rows[22]["value"] == 5
    assert rows[22]["cohort_n"] == 2
    assert rows[22]["z_score"] == 1.0
