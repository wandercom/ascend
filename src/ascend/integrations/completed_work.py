"""Select the completed Linear issues behind a snapshot's bug-fix share."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from ascend.worktime import parse_instant


def workflow_type(issue: dict[str, Any]) -> str:
    """Prefer the workflow type, keeping the original name checks for older reads."""
    state = issue.get("state")
    if not isinstance(state, dict):
        return ""
    raw_type = state.get("type")
    kind = raw_type.strip().lower() if isinstance(raw_type, str) else ""
    if kind:
        return kind
    raw_name = state.get("name")
    name = raw_name.lower() if isinstance(raw_name, str) else ""
    if "done" in name or "complete" in name:
        return "completed"
    if "progress" in name or "started" in name:
        return "started"
    return ""


def _issue_key(issue: dict[str, Any]) -> str | int | None:
    for field in ("id", "identifier"):
        key = issue.get(field)
        if type(key) is int or (isinstance(key, str) and key.strip()):
            return key
    return None


def completed_issues(
    issues: Iterable[dict[str, Any]], since: datetime, until: Optional[datetime] = None,
) -> list[dict[str, Any]]:
    """Return distinct completions in [since, until) across all team reads.

    Fall back to the update time for older issues without a completion time.
    With neither timestamp, keep the state-only result from the original read.
    """
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    else:
        since = since.astimezone(timezone.utc)
    if until is not None and until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    if until is not None and until <= since:
        return []

    completed: list[dict[str, Any]] = []
    seen: set[str | int] = set()
    for issue in issues:
        if workflow_type(issue) != "completed":
            continue
        at = parse_instant(issue.get("completedAt"))
        if at is None:
            at = parse_instant(issue.get("updatedAt"))
        if at is not None and (at < since or (until is not None and at >= until)):
            continue

        # Only a stable issue key can establish that two records are the same.
        key = _issue_key(issue)
        if key is not None:
            if key in seen:
                continue
            seen.add(key)
        completed.append(issue)
    return completed
