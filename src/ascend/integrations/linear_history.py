"""Linear sync requires an explicit last history page for each member and team."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from ascend.integrations import linear, linear_window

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
      history(first: $first) {
        nodes {
          createdAt
          fromState { name type }
          toState { name type }
        }
        pageInfo { hasNextPage endCursor }
      }
    }
    pageInfo { hasNextPage endCursor }
  }
}
"""

_ISSUE_HISTORY_QUERY = """
query($issueId: String!, $first: Int!, $cursor: String!) {
  issue(id: $issueId) {
    id
    history(first: $first, after: $cursor) {
      nodes {
        createdAt
        fromState { name type }
        toState { name type }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""


def read_linear_for_sync(
    api_key: str, team_ids: list[str], member_names: list[str], since: datetime,
) -> linear_window.LinearRead:
    """Read issues once per team and collect reopenings across all history pages."""
    teams = list(dict.fromkeys(team_ids))
    # An empty member list asks the window reader for issues only.
    read = linear_window.read_linear(api_key, teams, [], since)
    if read.status != "complete":
        return read

    after = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    for name in dict.fromkeys(member_names):
        found: set[tuple[Any, datetime]] = set()
        for team_id in teams:
            problem = _read_reopens(api_key, team_id, name, after, found)
            if problem:
                return linear_window._failed(
                    read, f"team {team_id}, member {name}: history pagination failed: {problem}",
                )
        read.reopens[name] = sorted(at for _, at in found)
    return read


def _read_reopens(
    api_key: str, team_id: str, member_name: str, after: str,
    found: set[tuple[Any, datetime]],
) -> Optional[str]:
    """Collect transitions for one history, returning a reason if it is incomplete."""
    member_name = member_name.strip()
    if not member_name:
        return None

    cursor: Optional[str] = None
    seen_cursors: set[str] = set()
    while True:
        variables: dict[str, Any] = {
            "teamId": team_id, "assignee": member_name, "after": after, "first": 50,
        }
        if cursor is not None:
            variables["cursor"] = cursor
        result = linear._graphql(api_key, _HISTORY_QUERY, variables)
        data = result.get("issues") if isinstance(result, dict) else None
        if not isinstance(data, dict):
            return "missing or invalid issues response"
        nodes = data.get("nodes")
        if not isinstance(nodes, list):
            return "missing or invalid issue list"
        for issue in nodes:
            if not isinstance(issue, dict) or not linear._assignee_matches(issue, member_name):
                continue
            problem = _read_issue_history(api_key, issue, found)
            if problem:
                label = issue.get("identifier") or issue.get("id") or "unknown"
                return f"issue {label}: {problem}"

        cursor, problem = _next_cursor(data.get("pageInfo"), seen_cursors)
        if cursor is None:
            return problem


def _read_issue_history(
    api_key: str, issue: dict[str, Any], found: set[tuple[Any, datetime]],
) -> Optional[str]:
    """Finish one issue's history before advancing the enclosing issue list."""
    issue_id = issue.get("id")
    key = issue_id or issue.get("identifier") or id(issue)
    history = issue.get("history") or {}
    seen_cursors: set[str] = set()
    while True:
        if not isinstance(history, dict):
            return "missing or invalid history response"
        nodes = history.get("nodes")
        # Only the initial, unpaginated reply may omit history pageInfo.
        cursor: Optional[str] = None
        if seen_cursors or "pageInfo" in history:
            if not isinstance(nodes, list):
                return "missing or invalid history nodes"
            cursor, problem = _next_cursor(history.get("pageInfo"), seen_cursors)
            if problem:
                return problem
        if cursor is not None and (not isinstance(issue_id, str) or not issue_id.strip()):
            return "missing or invalid issue ID"
        for node in nodes or []:
            at = linear_window._reopened_at(node)
            if at is not None:
                found.add((key, at))
        if cursor is None:
            return None

        variables = {"issueId": issue_id, "first": 50, "cursor": cursor}
        try:
            result = linear._graphql(api_key, _ISSUE_HISTORY_QUERY, variables)
        except Exception as exc:
            return f"could not fetch history page ({type(exc).__name__})"
        data = result.get("issue") if isinstance(result, dict) else None
        if not isinstance(data, dict):
            return "missing or invalid issue response"
        if data.get("id", issue_id) != issue_id:
            return "history returned for a different issue"
        history = data.get("history")


def _next_cursor(
    page: Any, seen_cursors: set[str],
) -> tuple[Optional[str], Optional[str]]:
    """Return (cursor, problem). Only an explicit last page has neither."""
    if not isinstance(page, dict):
        return None, "missing or invalid pageInfo"
    has_next = page.get("hasNextPage")
    if has_next is False:
        return None, None
    if has_next is not True:
        return None, "missing or invalid hasNextPage"
    next_cursor = page.get("endCursor")
    if next_cursor is None:
        return None, "missing endCursor"
    if not isinstance(next_cursor, str):
        return None, "invalid endCursor (expected a string)"
    if not next_cursor.strip():
        return None, "blank endCursor"
    if next_cursor in seen_cursors:
        return None, "repeated endCursor"
    seen_cursors.add(next_cursor)
    return next_cursor, None
