"""Full-roster comparisons and explicit gaps (ANALYSIS_STANDARD.md §0, §1.D, §5)."""

from __future__ import annotations

import inspect
import re

import pytest

from ascend.analysis import peer_comparison
from ascend.analysis.peer_comparison import compare_peers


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


def test_public_comparison_helper() -> None:
    helpers = [
        fn
        for name, fn in inspect.getmembers(peer_comparison, inspect.isfunction)
        if not name.startswith("_")
        and fn.__module__ == peer_comparison.__name__
        and len(inspect.signature(fn).parameters) == 3
    ]
    assert len(helpers) == 1, helpers
    assert helpers[0] is compare_peers


def _by_id(result: dict, field: str = "cohort_n") -> dict[int, dict]:
    """Identify comparisons and exclusions by their row fields."""
    matches = [
        group
        for group in result.values()
        if isinstance(group, (list, tuple))
        and any(isinstance(row, dict) and field in row for row in group)
    ]
    assert len(matches) == 1, result
    rows = result["exclusions" if field == "reason" else "comparisons"]
    assert rows is matches[0]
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
    result = compare_peers(
        profiles=roster, values=reviews, visible_member_ids={member_id},
    )
    assert result["eligible_member_ids"] == [11, 12, 13]
    rows = _by_id(result)

    assert set(rows) == {member_id}
    row = rows[member_id]
    assert row["value"] == count
    assert row["cohort_n"] == 3
    assert row["gap"] is None
    # Mean 2 and population SD sqrt(8/3), shown to two decimal places.
    assert round(row["z_score"], 2) == score


@pytest.mark.parametrize("same_cohort", [False, True])
def test_exclusions_leave_cohort_unchanged(
    roster, reviews, excluded, same_cohort,
) -> None:
    if same_cohort:
        for member in excluded:
            member["level"] = roster[0]["level"]
    reviews.update({member["member_id"]: 80 for member in excluded})
    result = compare_peers(roster + excluded, reviews)

    assert result["eligible_member_ids"] == [11, 12, 13]
    rows = _by_id(result)
    assert set(rows) == {11, 12, 13}
    for member_id, count, score in [(11, 0, -1.22), (12, 2, 0.0), (13, 4, 1.22)]:
        assert rows[member_id]["value"] == count
        assert rows[member_id]["cohort_n"] == 3
        assert round(rows[member_id]["z_score"], 2) == score
    reasons = _by_id(result, "reason")
    assert set(reasons) == {14, 15, 16, 17, 18}
    assert {mid: row["reason"] for mid, row in reasons.items()} == {
        14: "engineering_manager",
        15: "product_manager",
        16: "qa",
        17: "intern",
        18: "departed",
    }
    for row in reasons.values():
        assert isinstance(row["reason"], str) and row["reason"].strip()


@pytest.mark.parametrize("member_id", [14, 15, 16, 17, 18])
def test_each_exclusion_has_a_reason(roster, reviews, excluded, member_id) -> None:
    member = next(m for m in excluded if m["member_id"] == member_id)
    reviews[member_id] = 80
    result = compare_peers(roster + [member], reviews)

    reasons = _by_id(result, "reason")
    assert set(reasons) == {member_id}
    assert set(_by_id(result)) == {11, 12, 13}
    reason = reasons[member_id]["reason"]
    assert isinstance(reason, str) and reason.strip()


@pytest.mark.parametrize(
    "fields,reason",
    [
        ({"status": "resigned"}, "departed"),
        ({"status": "  ReSiGnEd "}, "departed"),
        ({"status": "unverified"}, "unrecognized_status"),
        ({"status": "formerly active"}, "unrecognized_status"),
        ({"status": " UNKNOWN "}, "missing_status"),
        ({"status": None}, "missing_status"),
        ({"title": "Manager, Product"}, "product_manager"),
        ({"title": "Software Development Manager"}, "engineering_manager"),
        ({"role": "  MGR_of_PRODUCT "}, "product_manager"),
        ({"role": "Sr. Software-Development Mgr"}, "engineering_manager"),
        (
            {"title": None, "role": "Manager, Software Development"},
            "engineering_manager",
        ),
    ],
)
def test_excluded_profile_cannot_shift_visible_score(
    roster, reviews, fields, reason,
) -> None:
    other = {**_profile(14, "Neri"), **fields}
    result = compare_peers(roster + [other], {**reviews, 14: 80}, {13})

    assert result["eligible_member_ids"] == [11, 12, 13]
    assert result["exclusions"] == [
        {"member_id": 14, "member": "Neri", "reason": reason},
    ]
    (row,) = result["comparisons"]
    assert row["member_id"] == 13
    assert row["cohort_n"] == 3
    assert row["z_score"] == 1.22


def test_current_engineers_with_similar_titles_remain_eligible(roster, reviews) -> None:
    roster[0].update(title="Product Engineer", status="  ACTIVE ")
    roster[1].update(title="Software Development Engineer", status="pip")
    roster[2].update(title="Internal Tools Engineer", status="needs_attention")
    result = compare_peers(roster, reviews, {13})

    assert result["eligible_member_ids"] == [11, 12, 13]
    assert result["exclusions"] == []
    (row,) = result["comparisons"]
    assert row["cohort_n"] == 3
    assert row["z_score"] == 1.22


def test_unknown_tenure_is_named_in_the_ramping_cohort(roster, reviews) -> None:
    del roster[0]["tenure_weeks"]
    roster[1]["tenure_weeks"] = None
    roster[2]["tenure_weeks"] = 0.0
    rows = _by_id(compare_peers(roster, reviews))

    for mid, score in [(11, -1.22), (12, 0.0), (13, 1.22)]:
        assert rows[mid]["tenure_unknown"] is (mid in {11, 12})
        assert rows[mid]["cohort_key"] == "level=senior|ramp=ramping|crit=standard"
        assert rows[mid]["cohort_n"] == 3
        assert rows[mid]["z_score"] == score
        assert rows[mid]["gap"] is None


def test_unknown_tenure_does_not_hide_metric_gaps(roster) -> None:
    for member in roster:
        member["tenure_weeks"] = None
    roster[1]["has_data"] = False
    result = compare_peers(roster, {11: 0, 12: 80})

    assert result["eligible_member_ids"] == [11, 12, 13]
    rows = _by_id(result)
    assert rows[11]["value"] == 0
    assert rows[11]["gap"] == "no_comparable_peers"
    assert rows[12]["gap"] == rows[13]["gap"] == "missing_measurement"
    for row in rows.values():
        assert row["tenure_unknown"] is True
        assert row["cohort_n"] == 1
        assert row["z_score"] is None


def test_only_measured_values_contribute_to_standing(roster) -> None:
    rows = _by_id(compare_peers(roster, {11: 0, 13: 4}))

    for member_id, count, score in [(11, 0, -1.0), (13, 4, 1.0)]:
        row = rows[member_id]
        assert row["value"] == count
        assert row["cohort_n"] == 2
        assert row["z_score"] == score


def test_missing_measurement_is_named(roster) -> None:
    rows = _by_id(compare_peers(roster, {11: 0, 13: 4}))

    assert set(rows) == {11, 12, 13}
    assert rows[12]["value"] is None
    assert rows[12]["gap"] == "missing_measurement"
    _assert_gap(rows[12], r"missing|unmeasured|not measured|no (measurement|value)")


def test_critical_system_has_no_comparable_peers(roster, reviews) -> None:
    roster[2]["criticality"] = "critical"
    rows = _by_id(compare_peers(roster, reviews, {13}))

    assert set(rows) == {13}
    assert rows[13]["value"] == 4
    assert rows[13]["cohort_n"] == 1
    assert rows[13]["gap"] == "no_comparable_peers"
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
    rows = _by_id(compare_peers(roster + [other], reviews, {13}))

    assert set(rows) == {13}
    assert rows[13]["cohort_n"] == 3
    assert round(rows[13]["z_score"], 2) == 1.22


def test_identical_names_stay_separate() -> None:
    profiles = [_profile(21, "Vemi"), _profile(22, "Vemi")]
    # The values arrive in a different order from the roster.
    rows = _by_id(compare_peers(profiles, {22: 5, 21: 1}))

    assert {mid: row["value"] for mid, row in rows.items()} == {21: 1, 22: 5}
    assert rows[21]["z_score"] == -1.0
    assert rows[22]["z_score"] == 1.0


def test_selection_distinguishes_identical_names() -> None:
    profiles = [_profile(21, "Vemi"), _profile(22, "Vemi")]
    rows = _by_id(compare_peers(profiles, {21: 1, 22: 5}, {22}))

    assert set(rows) == {22}
    assert rows[22]["value"] == 5
    assert rows[22]["cohort_n"] == 2
    assert rows[22]["z_score"] == 1.0
