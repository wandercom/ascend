"""Compare one measured dimension across the eligible roster (ANALYSIS_STANDARD §5)."""

from __future__ import annotations

import math
import re
from fractions import Fraction
from typing import Any, Iterable, Mapping

from .cohorts import cohort_key
from .normalization import cohort_stats, zscore

# The roster importer records coaching states in the same field as "active".
_CURRENT_STATUSES = {"active", "pip", "needs_attention"}
_DEPARTED_STATUSES = {
    "departed", "inactive", "left", "offboarded", "resigned", "terminated",
}

_EXCLUDED_ROLES = {
    "engineering_manager": (
        r"\b(em|(eng(ineering)?|software development) (manager|mgr)|"
        r"(manager|mgr) (of )?((software )?engineering|software development))\b"
    ),
    "product_manager": (
        r"\b(pm|product (manager|mgr)|(manager|mgr) (of )?product)\b"
    ),
    "qa": r"\b(qa|quality assurance)\b",
    "intern": r"\b(intern|internship)\b",
}


def _exclusion_reason(profile: Mapping[str, Any]) -> str | None:
    status = (profile.get("status") or "").strip().lower()
    if status in _DEPARTED_STATUSES:
        return "departed"

    # Match whole words in free-text job titles, including "QA" and "PM" but
    # leaving titles like "Internal Tools Engineer" and "Product Engineer" alone.
    has_role = False
    for field in ("title", "role"):
        role = re.sub(r"[\W_]+", " ", (profile.get(field) or "").lower()).strip()
        if not role or role == "unknown":
            continue
        has_role = True
        for reason, pattern in _EXCLUDED_ROLES.items():
            if re.search(pattern, role):
                return reason
    if not has_role:
        return "missing_title_or_role"
    if not status or status == "unknown":
        return "missing_status"
    if status not in _CURRENT_STATUSES:
        return "unrecognized_status"
    return None


def _measurement(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _cohort_scores(measured: dict[int, float]) -> dict[int, float]:
    if len(measured) < 2:
        return {}

    # A common shift and positive scale preserve z-scores. Map the range to
    # [0, 1] before the float math so large values cannot overflow the variance
    # and even adjacent large integer counts retain their difference.
    low = Fraction(min(measured.values()))
    span = Fraction(max(measured.values())) - low or 1
    scaled = {
        member_id: float((Fraction(value) - low) / span)
        for member_id, value in measured.items()
    }
    stats = cohort_stats(list(scaled.values()))
    return {
        member_id: round(zscore(value, stats), 2)
        for member_id, value in scaled.items()
    }


def compare_peers(
    profiles: Iterable[Mapping[str, Any]],
    values: Mapping[int, float | None],
    visible_member_ids: set[int] | None = None,
) -> dict:
    """Compare a single metric by member ID, in roster order.

    Supply the full roster. Each profile needs a unique integer ``member_id``
    (or ``id``), a job ``title`` or ``role``, and ``status``. Missing or duplicate
    IDs raise ValueError. Only active, pip and needs_attention are current
    statuses. Missing roles and missing or unrecognized statuses are recorded
    in ``exclusions``.
    The cohort key uses ``level``, ``tenure_weeks`` and ``criticality`` as supplied.
    Unknown tenure still groups with ramping peers but is marked separately
    by ``tenure_unknown`` so the comparison gap remains available for the metric.

    Pass observed values keyed by ID. An absent value, None, a boolean, a
    non-finite number or ``has_data=False`` means unmeasured. Zero counts.

    ``eligible_member_ids`` and ``exclusions`` describe the full roster. Only
    ``comparisons`` is filtered (None shows all, an empty set shows none).
    ``cohort_n`` counts measured members, including the subject when measured.
    A missing measurement or a lone observation gets a named gap and no z-score.
    """
    seen: set[int] = set()
    eligible: dict[int, dict] = {}
    exclusions = []
    cohorts: dict[str, dict[int, float]] = {}

    for profile in profiles:
        member_id = profile.get("member_id", profile.get("id"))
        if type(member_id) is not int:
            raise ValueError("Each profile needs an integer member_id or id")
        if member_id in seen:
            raise ValueError(f"Duplicate member_id {member_id}")
        seen.add(member_id)

        member = {
            "member_id": member_id,
            "member": profile.get("name", profile.get("member")),
        }
        reason = _exclusion_reason(profile)
        if reason:
            exclusions.append({**member, "reason": reason})
            continue

        tenure_weeks = profile.get("tenure_weeks")
        key = cohort_key(
            profile.get("level"),
            tenure_weeks,
            profile.get("criticality"),
        )
        value = None
        if profile.get("has_data", True):
            value = _measurement(values.get(member_id))
        eligible[member_id] = {
            **member,
            "cohort_key": key,
            "tenure_unknown": tenure_weeks is None,
            "value": value,
        }
        measured = cohorts.setdefault(key, {})
        if value is not None:
            measured[member_id] = value

    scores: dict[int, float] = {}
    for measured in cohorts.values():
        scores.update(_cohort_scores(measured))

    comparisons = []
    for member_id, row in eligible.items():
        if visible_member_ids is not None and member_id not in visible_member_ids:
            continue
        cohort_n = len(cohorts[row["cohort_key"]])
        gap = None
        if row["value"] is None:
            gap = "missing_measurement"
        elif cohort_n < 2:
            gap = "no_comparable_peers"
        comparisons.append(
            {
                **row,
                "cohort_n": cohort_n,
                "z_score": scores.get(member_id),
                "gap": gap,
            }
        )

    return {
        "eligible_member_ids": list(eligible),
        "exclusions": exclusions,
        "comparisons": comparisons,
    }
