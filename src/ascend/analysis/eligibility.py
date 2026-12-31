"""Roster eligibility for individual contributor comparisons (ANALYSIS_STANDARD.md §5)."""

from __future__ import annotations

import re


_ROLE_EXCLUSIONS = (
    (
        r"\b(?:eng(?:ineering)? (?:manager|mgr)|manager (?:of )?(?:software )?engineering|em)\b",
        "Engineering Manager",
    ),
    (r"\b(?:product (?:manager|mgr)|pm)\b", "Product Manager (PM)"),
    (r"\b(?:quality assurance|qa)\b", "QA (Quality Assurance)"),
    (r"\bintern\b", "Intern"),
)


def exclusion_reason(status: str | None, title: str | None) -> str | None:
    """Return the reason to exclude a member, or None if eligible.

    Only explicit roles disqualify active members. An absent title or a lack
    of activity says nothing about a member's role.
    """
    status = (status or "").strip()
    if status.casefold() != "active":
        return f"Status: {status or 'unknown'}"

    # Treat punctuation as a separator, but never match "intern" in "internal".
    role = re.sub(r"[\W_]+", " ", (title or "").casefold())
    for pattern, reason in _ROLE_EXCLUSIONS:
        if re.search(pattern, role):
            return reason
    return None
