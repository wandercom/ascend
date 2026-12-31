"""Select the completed Linear issues behind a snapshot's bug-fix share."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from ascend.worktime import parse_instant

_Key = str | int
_UNDATED = datetime.min.replace(tzinfo=timezone.utc)


def _state_type(state: dict[str, Any]) -> str:
    raw_type = state.get("type")
    return raw_type.strip().lower() if isinstance(raw_type, str) else ""


def workflow_type(issue: dict[str, Any]) -> str:
    """Prefer the workflow type, keeping the original name checks for older reads."""
    state = issue.get("state")
    if not isinstance(state, dict):
        return ""
    kind = _state_type(state)
    if kind:
        return kind
    raw_name = state.get("name")
    name = raw_name.lower() if isinstance(raw_name, str) else ""
    if "done" in name or "complete" in name:
        return "completed"
    if "progress" in name or "started" in name:
        return "started"
    return ""


def _key(value: Any) -> _Key | None:
    if type(value) is int or (isinstance(value, str) and value.strip()):
        return value
    return None


def _revision(issue: dict[str, Any]) -> tuple[datetime, bool, bool]:
    """For the same edit, prefer explicit workflow and completion fields."""
    updated = parse_instant(issue.get("updatedAt"))
    completed = parse_instant(issue.get("completedAt"))
    state = issue.get("state")
    typed = isinstance(state, dict) and bool(_state_type(state))
    return updated or completed or _UNDATED, typed, completed is not None


def _latest_issues(issues: Iterable[dict[str, Any]]) -> Iterable[dict[str, Any]]:
    # Look through every team before resolving identifier-only legacy records.
    # Once two IDs claim an identifier, it cannot establish either identity.
    aliases: dict[_Key, _Key | None] = {}
    records = []
    for issue in issues:
        issue_id = _key(issue.get("id"))
        identifier = _key(issue.get("identifier"))
        records.append((issue, issue_id, identifier))
        if issue_id is not None and identifier is not None:
            if aliases.setdefault(identifier, issue_id) != issue_id:
                aliases[identifier] = None

    latest: dict[tuple[str, _Key], dict[str, Any]] = {}
    for position, (issue, issue_id, identifier) in enumerate(records):
        if issue_id is None and identifier is not None:
            issue_id = aliases.get(identifier)
        if issue_id is not None:
            key = ("id", issue_id)
        elif identifier is not None:
            key = ("identifier", identifier)
        else:
            key = ("row", position)
        if key not in latest or _revision(issue) > _revision(latest[key]):
            latest[key] = issue
    return latest.values()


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
    # A later read can reopen an issue or move its completion out of the window.
    for issue in _latest_issues(issues):
        if workflow_type(issue) != "completed":
            continue
        at = parse_instant(issue.get("completedAt"))
        if at is None:
            at = parse_instant(issue.get("updatedAt"))
        if at is not None and (at < since or (until is not None and at >= until)):
            continue

        completed.append(issue)
    return completed
