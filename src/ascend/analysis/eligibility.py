"""Roster eligibility for individual contributor comparisons (ANALYSIS_STANDARD.md §5)."""

from __future__ import annotations

import re


_ROLE_EXCLUSIONS = (
    (
        r"\b(?:(?:eng(?:ineering)?|software development) (?:team )?(?:manager|mgr)|"
        r"(?:manager|mgr) (?:of )?(?:(?:software )?eng(?:ineering)?|software development)|"
        r"e ?m)\b",
        "engineering_manager",
    ),
    (
        r"\b(?:product (?:manager|mgr)|(?:manager|mgr) (?:of )?product|p ?m)\b",
        "product_manager",
    ),
    (r"\b(?:quality assurance|q ?a)\b", "qa"),
)

_INTERN_ROLE = re.compile(r"\bintern(?:ship)?\b")
_INTERN_RESPONSIBILITY = re.compile(
    r"\bmentor(?:ing|ship)?\b|"
    r"\b(?:coach|buddy|advisor|supervisor|coordinator|recruiter|trainer|onboarding|lead)\W*$"
)

_DASHBOARD_REASONS = {
    "engineering_manager": "Engineering Manager",
    "product_manager": "Product Manager (PM)",
    "qa": "QA (Quality Assurance)",
    "intern": "Intern",
}


def exclusion_reason(status: str | None, title: str | None) -> str | None:
    """Return the reason to exclude a member, or None if eligible.

    Only explicit roles disqualify active members. An absent title or a lack
    of activity says nothing about a member's role.
    """
    # Team-tracker imports store coaching states in the same free-form field
    # as employment status. Never echo private roster notes in the dashboard.
    status = re.sub(r"[\W_]+", " ", (status or "").casefold()).strip()
    if status not in ("active", "pip", "p i p", "needs attention", "on improvement plan"):
        return f"Status: {status}" if status in ("inactive", "departed") else "Status: unknown"

    role = excluded_role(title)
    return _DASHBOARD_REASONS[role] if role else None


def excluded_role(title: str | None) -> str | None:
    """Return the shared exclusion code for an explicit role in a job title."""
    title = (title or "").casefold().replace("_", " ")
    role = re.sub(r"\W+", " ", title)
    for pattern, reason in _ROLE_EXCLUSIONS:
        if re.search(pattern, role):
            return reason

    # "Intern" may describe a responsibility like "Intern Program Mentor".
    # Keep title segments separate so this can't hide an actual internship.
    if _INTERN_ROLE.search(role):
        for part in re.split(r"[,;:/|()&+–—]|\s-\s|\b(?:and|for)\b", title):
            for qualifier in _INTERN_ROLE.split(part)[1:]:
                if not _INTERN_RESPONSIBILITY.search(qualifier):
                    return "intern"
    return None
