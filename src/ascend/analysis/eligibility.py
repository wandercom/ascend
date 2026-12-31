"""Roster eligibility for individual contributor comparisons (ANALYSIS_STANDARD.md §5)."""

from __future__ import annotations

import re
from itertools import pairwise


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
_INTERN_JOB = re.compile(r"\b(?:engineer(?:ing)?|developer|swe)\b")
_SUPPORT_ROLES = r"coach|buddy|advisor|supervisor|coordinator|recruiter|trainer|onboarding|lead"
_DUTY_BEFORE_INTERN = re.compile(
    rf"\b(?:mentor(?:ing|ship)?|{_SUPPORT_ROLES}) (?:for|to|of)\b|"
    r"\bmentoring(?: an?| the)?$"
)
_DUTY_AFTER_INTERN = re.compile(
    rf"\bmentor(?:ing|ship)?\b|\b(?:{_SUPPORT_ROLES})$"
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

    # Keep separate titles distinct and check both sides of each intern reference.
    if _INTERN_ROLE.search(role):
        for part in re.split(r"[^\w\s-]+|\s-\s|\band\b", title):
            segment = re.sub(r"\W+", " ", part)
            for before, after in pairwise(_INTERN_ROLE.split(segment)):
                if not _is_intern_duty(before, after):
                    return "intern"
    return None


def _is_intern_duty(before: str, after: str) -> bool:
    if _DUTY_BEFORE_INTERN.search(before.rstrip()):
        return True

    # "Intern Program Mentor" describes a duty. In "Intern Software Engineer"
    # the job is already explicit, even if a mentoring duty follows it.
    qualifier = after.partition(" for ")[0].strip()
    duty = _DUTY_AFTER_INTERN.search(qualifier)
    return duty is not None and not _INTERN_JOB.search(qualifier, 0, duty.start())
