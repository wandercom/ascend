"""Explicit role exclusions across dashboard rankings and peer comparisons (§5)."""

from __future__ import annotations

import pytest

from ascend.analysis.eligibility import exclusion_reason
from ascend.analysis.peer_comparison import compare_peers
from tests.test_analysis_peer_comparison import (
    _by_id,
    _profile,
    reviews as reviews,
    roster as roster,
)
from tests.test_dashboard_eligibility import _check_exclusion, _seed, _words
from tests.test_reports import isolated_home as isolated_home


# The same title has a dashboard label and a peer comparison reason code.
EXCLUDED_TITLES = [
    ("Software Development Manager", "Engineering Manager", "engineering_manager"),
    ("Sr. Software-Development Mgr", "Engineering Manager", "engineering_manager"),
    ("Manager, Software Development", "Engineering Manager", "engineering_manager"),
    ("Engineering Team Manager", "Engineering Manager", "engineering_manager"),
    ("Senior ENG-Team Mgr.", "Engineering Manager", "engineering_manager"),
    ("Mgr. of Eng.", "Engineering Manager", "engineering_manager"),
    ("E.M.", "Engineering Manager", "engineering_manager"),
    ("Q.A. Engineer", "QA (Quality Assurance)", "qa"),
    ("P.M.", "Product Manager (PM)", "product_manager"),
    ("Engineering Internship", "Intern", "intern"),
    ("Intern SWE", "Intern", "intern"),
    ("Intern Software Engineer", "Intern", "intern"),
    ("Intern Software Engineer • Peer Mentor", "Intern", "intern"),
    ("Engineering Intern • Peer Mentor", "Intern", "intern"),
    ("Intern Backend Developer Peer Mentor", "Intern", "intern"),
    ("Intern Mentor & Engineering Intern", "Intern", "intern"),
    ("Mentoring Program Intern", "Intern", "intern"),
]


@pytest.mark.parametrize(
    "title,reason",
    [(title, dashboard) for title, dashboard, _ in EXCLUDED_TITLES],
)
def test_dashboard_excludes_high_scoring_role(isolated_home, title, reason) -> None:
    _seed(
        isolated_home,
        (13, "Tavi", "Senior Engineer", "active", 8),
        (14, "Neri", title, "active", 90),
    )
    data, _ = _check_exclusion([("Tavi", 8)], "Neri", _words(reason).strip())
    assert data["excluded_members"] == [
        {"member_id": 14, "member": "Neri", "reason": reason},
    ]


def _assert_review_cohort(result: dict) -> None:
    assert result["eligible_member_ids"] == [11, 12, 13]
    rows = _by_id(result)
    assert set(rows) == {11, 12, 13}
    for member_id, count, score in [(11, 0, -1.22), (12, 2, 0.0), (13, 4, 1.22)]:
        row = rows[member_id]
        assert row["value"] == count
        assert row["cohort_n"] == 3
        assert row["z_score"] == score
        assert row["gap"] is None


@pytest.mark.parametrize(
    "title,reason",
    [(title, peer) for title, _, peer in EXCLUDED_TITLES],
)
def test_excluded_role_cannot_shift_peer_scores(roster, reviews, title, reason) -> None:
    other = _profile(14, "Neri", title)
    result = compare_peers(roster + [other], {**reviews, 14: 80})

    assert result["exclusions"] == [
        {"member_id": 14, "member": "Neri", "reason": reason},
    ]
    _assert_review_cohort(result)


@pytest.mark.parametrize("title", [
    "Software Engineer, Intern Mentor", "Intern Mentor & Software Engineer",
    "Software Engineer, Intern Program Mentor",
    "Software Engineer, Mentor for the Intern Program",
    "Software Engineer, Intern Technical Mentor",
    "Software Engineer, Mentor for the Summer Intern Program",
    "Software Engineer, Mentoring the Intern Program",
    "Software Engineer, Coach for the Intern Program",
    "Software Engineer, Intern Mentor for the Internship Program",
])
def test_intern_mentor_contributes_two_reviews(roster, reviews, title) -> None:
    assert exclusion_reason("active", title) is None
    roster[1]["title"] = title
    result = compare_peers(roster, reviews)

    assert result["exclusions"] == []
    _assert_review_cohort(result)


@pytest.mark.parametrize("status,role", [
    ("pip", "Software Development Engineer"),
    ("pip", "Software Engineer, MENTOR_for_the_Intern-Program"),
    ("needs_attention", "Software Engineer, Intern Mentor"),
])
def test_coaching_status_with_role_but_no_title(roster, reviews, status, role) -> None:
    assert exclusion_reason(status, role) is None
    roster[1].update(status=status, title=None, role=role)
    result = compare_peers(roster, reviews)

    assert result["exclusions"] == []
    _assert_review_cohort(result)


@pytest.mark.parametrize(
    "status,title,dashboard_reason,peer_reason",
    [
        ("active", None, None, "missing_title_or_role"),
        ("On improvement plan", "Engineer", None, "unrecognized_status"),
        ("", "Engineer", "Status: unknown", "missing_status"),
        ("inactive", "Engineering Team Manager", "Status: inactive", "departed"),
    ],
)
def test_status_and_missing_title_rules_stay_distinct(
    status, title, dashboard_reason, peer_reason,
) -> None:
    assert exclusion_reason(status, title) == dashboard_reason
    member = _profile(14, "Neri", status=status)
    member["title"] = title
    result = compare_peers([member], {14: 80})

    assert result["eligible_member_ids"] == []
    assert result["exclusions"] == [
        {"member_id": 14, "member": "Neri", "reason": peer_reason},
    ]
