"""One Linear read per run, kept as timed events.

Issues are read once per team ("updated since the window start") and shared
out to members locally. A completed issue counts at its ``completedAt``, so
it is counted once and on the day it was completed, however often it is
updated afterwards. A reopening counts at the time of that transition.

A failed read is reported as failed: nothing here turns a provider error
into a zero.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Any, Optional

from pydantic import BaseModel

from ascend.integrations import linear
from ascend.sync_windows import Window
from ascend.worktime import parse_instant

# fromisoformat assumes midnight for a bare calendar or week date and can
# mistake an offset (including Z expanded to +00:00) for the time of day.
_DATE_WITHOUT_TIME = re.compile(
    r"(?:\d{4}-\d{2}-\d{2}|\d{8}|\d{4}-?W\d{2}(?:-?\d)?)"
    r"Z?(?:[+\u2212-][\d:.,]+)?"
)

_HISTORY_QUERY = """
query($teamId: ID!, $assignee: String!, $after: DateTimeOrDuration!, $first: Int!, $cursor: String) {
  issues(
    filter: {
      team: { id: { eq: $teamId } }
      or: [
        { assignee: { name: { containsIgnoreCase: $assignee } } }
        { assignee: { displayName: { containsIgnoreCase: $assignee } } }
      ]
      updatedAt: { gte: $after }
    }
    first: $first
    after: $cursor
    orderBy: updatedAt
  ) {
    nodes {
      id
      identifier
      assignee { name displayName }
      history {
        nodes {
          createdAt
          fromState { name type }
          toState { name type }
        }
      }
    }
    pageInfo { hasNextPage endCursor }
  }
}
"""


class LinearRead(BaseModel):
    """What one run read from Linear."""

    status: str = "complete"  # complete | failed | not_configured
    reason: Optional[str] = None
    since: Optional[datetime] = None
    issues: list[dict[str, Any]] = []
    reopens: dict[str, list[datetime]] = {}  # member name -> transition times


def linear_setup(config: Any) -> tuple[str, list[str], Optional[str]]:
    """API key, team ids, and why Linear is not configured (None when it is)."""
    api_key = os.environ.get(config.linear_api_key_env, "")
    if not api_key:
        return "", [], f"{config.linear_api_key_env} not set"
    team_ids = linear.get_effective_team_ids(config)
    if not team_ids:
        return api_key, [], "no linear team IDs configured"
    return api_key, team_ids, None


def read_linear(
    api_key: str, team_ids: list[str], member_names: list[str], since: datetime,
) -> LinearRead:
    """Read issues updated since ``since`` and each member's reopen transitions."""
    read = LinearRead(since=since)
    seen: set[Any] = set()
    for team_id in team_ids:
        issues = linear.fetch_recent_issues(api_key, team_id, since)
        if getattr(issues, "coverage_complete", None) is not True:
            return _failed(read, f"team {team_id}: issue read failed or was cut short")
        for position, issue in enumerate(issues, 1):
            field = _invalid_timestamp(issue)
            if field:
                label = _issue_label(issue, position)
                return _failed(read, f"team {team_id}, issue {label}: unreadable {field}")
            key = issue.get("id") or issue.get("identifier") or id(issue)
            if key not in seen:
                seen.add(key)
                read.issues.append(issue)
    for name in member_names:
        found: set[tuple[Any, datetime]] = set()
        for team_id in team_ids:
            if not _read_reopens(api_key, team_id, name, since, found):
                return _failed(read, f"team {team_id}: issue history read failed")
        read.reopens[name] = sorted(at for _, at in found)
    return read


def _failed(read: LinearRead, reason: str) -> LinearRead:
    read.status, read.reason = "failed", reason
    return read


def _issue_label(issue: dict[str, Any], position: int) -> str:
    for field in ("identifier", "id"):
        value = issue.get(field)
        if type(value) is int or (isinstance(value, str) and value.strip()):
            return str(value)
    return f"#{position}"


def _issue_time(value: Any) -> Optional[datetime]:
    if isinstance(value, str) and _DATE_WITHOUT_TIME.fullmatch(value.strip()):
        return None
    try:
        return parse_instant(value)
    except OverflowError:  # Applying the UTC offset can exceed datetime's range.
        return None


def _invalid_timestamp(issue: dict[str, Any]) -> Optional[str]:
    """Check supplied timestamps before deduplication and member filtering."""
    if "updatedAt" in issue and _issue_time(issue["updatedAt"]) is None:
        return "updatedAt"
    completed = issue.get("completedAt")
    if completed is not None and is_completed(issue) and _issue_time(completed) is None:
        return "completedAt"
    return None


def _read_reopens(
    api_key: str, team_id: str, member_name: str, since: datetime,
    found: set[tuple[Any, datetime]],
) -> bool:
    """Collect (issue, time) of every completed -> not-completed transition.

    Returns False when any page could not be read.
    """
    # Import locally because the sync reader uses this module's query and parser.
    from ascend.integrations import linear_history

    since_text = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    problem = linear_history._read_reopens(api_key, team_id, member_name, since_text, found)
    return problem is None


def _reopened_at(node: Any) -> Optional[datetime]:
    if not isinstance(node, dict):
        return None
    from_type = ((node.get("fromState") or {}).get("type") or "").lower()
    to_state = node.get("toState") or {}
    if from_type != "completed" or not to_state:
        return None
    if (to_state.get("type") or "").lower() == "completed":
        return None
    return parse_instant(node.get("createdAt"))


def _state(issue: dict[str, Any]) -> tuple[str, str]:
    state = issue.get("state") or {}
    return (state.get("type") or "").lower(), (state.get("name") or "").lower()


def is_completed(issue: dict[str, Any]) -> bool:
    kind, name = _state(issue)
    return kind == "completed" if kind else ("done" in name or "complete" in name)


def is_in_progress(issue: dict[str, Any]) -> bool:
    kind, name = _state(issue)
    return kind == "started" if kind else ("progress" in name or "started" in name)


def _is_bug(issue: dict[str, Any]) -> bool:
    labels = (issue.get("labels") or {}).get("nodes") or []
    return any(
        "bug" in (label.get("name") or "").lower()
        for label in labels if isinstance(label, dict)
    )


def member_issues(read: LinearRead, member_name: str) -> list[dict[str, Any]]:
    """The issues read that are assigned to ``member_name``."""
    return [i for i in read.issues if linear._assignee_matches(i, member_name)]


def slice_metrics(read: LinearRead, member_name: str, window: Window) -> dict[str, Any]:
    """Event-derived Linear metrics for one member in ``window``."""
    completed = touched = bugs = 0
    for issue in member_issues(read, member_name):
        updated = _issue_time(issue.get("updatedAt"))
        if is_completed(issue):
            completed_at = issue.get("completedAt")
            if window.contains(updated if completed_at is None else _issue_time(completed_at)):
                completed += 1
        if window.contains(updated):
            touched += 1
            bugs += 1 if _is_bug(issue) else 0
    return {
        "issues_completed": completed,
        "issues_touched": touched,
        "bug_issues": bugs,
        "bug_share": (bugs / touched) if touched else 0.0,
        "reopened": sum(1 for at in read.reopens.get(member_name, []) if window.contains(at)),
    }


def readings(read: LinearRead, member_name: str, window: Window) -> dict[str, Any]:
    """Point-in-time Linear readings: issues in progress now, among those
    updated since the window start."""
    count = 0
    for issue in member_issues(read, member_name):
        updated = _issue_time(issue.get("updatedAt"))
        if is_in_progress(issue) and updated is not None and updated >= window.since:
            count += 1
    return {"issues_in_progress": count}
