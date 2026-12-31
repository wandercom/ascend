"""Roster eligibility for individual contributor comparisons (ANALYSIS_STANDARD.md §5)."""

from __future__ import annotations

import re


_ROLE_EXCLUSIONS = (
    (
        r"\b(?:eng(?:ineering)? (?:team )?(?:manager|mgr)|"
        r"(?:manager|mgr) (?:of )?(?:software )?eng(?:ineering)?|e ?m)\b",
        "Engineering Manager",
    ),
    (
        r"\b(?:product (?:manager|mgr)|(?:manager|mgr) (?:of )?product|p ?m)\b",
        "Product Manager (PM)",
    ),
    (r"\b(?:quality assurance|q ?a)\b", "QA (Quality Assurance)"),
)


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

    title = (title or "").casefold().replace("_", " ")
    role = re.sub(r"\W+", " ", title)
    for pattern, reason in _ROLE_EXCLUSIONS:
        if re.search(pattern, role):
            return reason

    # An intern role can end a title segment or precede the job itself.
    # In "Intern Mentor", intern describes the responsibility, not the member.
    if "intern" in role.split():
        for part in re.split(r"[,;:/|()&+–—]|\s-\s|\b(?:and|for)\b", title):
            segment = re.sub(r"\W+", " ", part).strip()
            if re.search(r"\bintern(?: (?:[ivx]+|\d+))?$", segment):
                return "Intern"
            if re.match(r"intern (?:\w+ )*(?:engineer(?:ing)?|developer|swe)\b", segment):
                return "Intern"
    return None
