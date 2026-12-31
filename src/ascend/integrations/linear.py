"""Linear fetcher — GraphQL via urllib with pagination.

Ported from daily-report, adapted for member-centric queries.
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

_GRAPHQL_URL = "https://api.linear.app/graphql"

_RECENT_ISSUES_QUERY = """
query($teamId: ID!, $after: DateTimeOrDuration!, $first: Int!, $cursor: String) {
  issues(
    filter: {
      team: { id: { eq: $teamId } }
      updatedAt: { gte: $after }
    }
    first: $first
    after: $cursor
    orderBy: updatedAt
  ) {
    nodes {
      id
      identifier
      title
      state { name type }
      priority
      assignee { name displayName }
      labels { nodes { name } }
      createdAt
      updatedAt
      completedAt
      url
    }
    pageInfo { hasNextPage endCursor }
  }
}
"""

_FULL_ISSUES_QUERY = """
query($teamId: ID!, $first: Int!, $cursor: String) {
  issues(
    filter: {
      team: { id: { eq: $teamId } }
    }
    first: $first
    after: $cursor
    orderBy: updatedAt
  ) {
    nodes {
      identifier
      title
      state { name }
      priority
      assignee { name displayName }
      labels { nodes { name } }
      estimate
      dueDate
      project { name }
      completedAt
      createdAt
      updatedAt
      url
    }
    pageInfo { hasNextPage endCursor }
  }
}
"""


def _graphql(
    api_key: str, query: str, variables: dict[str, Any] | None = None,
    *, max_retries: int = 2, timeout: int = 15,
) -> dict[str, Any] | None:
    """Execute a GraphQL query against the Linear API."""
    payload = json.dumps({"query": query, "variables": variables or {}}).encode()

    for attempt in range(max_retries + 1):
        req = Request(
            _GRAPHQL_URL, data=payload,
            headers={"Authorization": api_key, "Content-Type": "application/json"},
            method="POST",
        )
        try:
            response = urlopen(req, timeout=timeout)
            body = json.loads(response.read().decode())

            if "errors" in body:
                err_msg = str(body["errors"][:1])
                is_transient = any(
                    s in err_msg.lower()
                    for s in ("ratelimit", "rate_limit", "too many", "timeout")
                )
                if is_transient and attempt < max_retries:
                    time.sleep(2 ** attempt)
                    continue
                return None
            return body.get("data")

        except HTTPError as e:
            if e.code == 429 and attempt < max_retries:
                retry_after = int(e.headers.get("Retry-After", 2 ** attempt))
                time.sleep(retry_after)
                continue
            return None
        except (URLError, json.JSONDecodeError, OSError):
            if attempt < max_retries:
                time.sleep(2 ** attempt)
                continue
            return None
    return None


class IssueBatch(list[dict[str, Any]]):
    """Existing list result with an explicit pagination-completeness receipt."""

    def __init__(self, values: list[dict[str, Any]], *, coverage_complete: bool = False):
        super().__init__(values)
        self.coverage_complete = coverage_complete


def fetch_recent_issues(
    api_key: str, team_id: str, since: datetime
) -> list[dict[str, Any]]:
    """Fetch issues updated since a timestamp with cursor pagination."""
    since_str = since.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    all_issues: list[dict[str, Any]] = []
    cursor = None
    seen_cursors: set[str] = set()
    complete = False

    while True:
        variables: dict[str, Any] = {"teamId": team_id, "after": since_str, "first": 50}
        if cursor:
            variables["cursor"] = cursor
        result = _graphql(api_key, _RECENT_ISSUES_QUERY, variables)
        if not isinstance(result, dict):
            break
        issues_data = result.get("issues")
        if not isinstance(issues_data, dict):
            break
        nodes = issues_data.get("nodes")
        if not isinstance(nodes, list) or not all(isinstance(node, dict) for node in nodes):
            break
        all_issues.extend(nodes)
        page_info = issues_data.get("pageInfo")
        if not isinstance(page_info, dict):
            break
        has_next = page_info.get("hasNextPage")
        if has_next is False:
            complete = True
            break
        if has_next is not True:
            break
        next_cursor = page_info.get("endCursor")
        if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    return IssueBatch(all_issues, coverage_complete=complete)


def fetch_all_issues(api_key: str, team_id: str) -> list[dict[str, Any]]:
    """Fetch all team issues (no date filter, expanded fields)."""
    all_issues: list[dict[str, Any]] = []
    cursor = None

    while True:
        variables: dict[str, Any] = {"teamId": team_id, "first": 50}
        if cursor:
            variables["cursor"] = cursor
        result = _graphql(api_key, _FULL_ISSUES_QUERY, variables)
        if result is None:
            break
        issues_data = result.get("issues", {})
        all_issues.extend(issues_data.get("nodes", []))
        page_info = issues_data.get("pageInfo", {})
        if page_info.get("hasNextPage") and page_info.get("endCursor"):
            cursor = page_info["endCursor"]
        else:
            break
    return all_issues


def fetch_member_issues(
    api_key: str, team_id: str, member_name: str, since: datetime
) -> list[dict[str, Any]]:
    """Fetch issues assigned to a specific member."""
    all_issues = fetch_recent_issues(api_key, team_id, since)
    return IssueBatch(
        [i for i in all_issues if _assignee_matches(i, member_name)],
        coverage_complete=getattr(all_issues, "coverage_complete", False) is True,
    )


def match_issues(
    issues: list[dict[str, Any]],
    labels: list[str],
    assignees: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Filter issues by label, assignee, or title keyword match."""
    matched = []
    for issue in issues:
        issue_labels = [
            n.get("name", "").lower()
            for n in issue.get("labels", {}).get("nodes", [])
        ]
        # Label match (strongest)
        if any(l.lower() in issue_labels for l in labels):
            matched.append(issue)
            continue

        assignee = issue.get("assignee") or {}
        display = (assignee.get("displayName") or "").lower()
        name = (assignee.get("name") or "").lower()
        has_assignee = bool(display or name)

        # Assignee match
        is_our_assignee = False
        if assignees:
            for a in assignees:
                if a.lower() in (display, name):
                    is_our_assignee = True
                    break
        if is_our_assignee:
            matched.append(issue)
            continue

        # Title keyword (weak, gated)
        if has_assignee and assignees and not is_our_assignee:
            continue
        title = issue.get("title", "").lower()
        if any(l.lower() in title for l in labels):
            matched.append(issue)

    return matched


def get_effective_team_ids(config: Any) -> list[str]:
    """Merge linear_team_id and linear_team_ids into a single list."""
    ids = list(getattr(config, "linear_team_ids", []) or [])
    singular = getattr(config, "linear_team_id", "") or ""
    if singular and singular not in ids:
        ids.insert(0, singular)
    return ids


_STALE_PRIORITY_QUERY = """
query($teamId: ID!, $first: Int!, $cursor: String) {
  issues(
    filter: {
      team: { id: { eq: $teamId } }
      state: { type: { nin: ["completed", "canceled", "triage"] } }
      or: [
        { priority: { in: [1, 2] } }
        { labels: { name: { in: ["high-impact", "High Impact", "urgent", "Urgent"] } } }
      ]
    }
    first: $first
    after: $cursor
    orderBy: updatedAt
  ) {
    nodes {
      identifier
      title
      state { name type }
      priority
      assignee { name displayName }
      labels { nodes { name } }
      updatedAt
      createdAt
      url
    }
    pageInfo { hasNextPage endCursor }
  }
}
"""


_PRIORITY_NAMES = {0: "None", 1: "Urgent", 2: "High", 3: "Medium", 4: "Low"}


def _is_backlog(state: dict[str, Any]) -> bool:
    """Use the workflow type when available, since display names can change."""
    raw_type = state.get("type")
    state_type = raw_type.strip().lower() if isinstance(raw_type, str) else ""
    if state_type:
        return state_type in ("backlog", "unstarted")
    name = state.get("name")
    return isinstance(name, str) and name.lower() in ("todo", "backlog", "triage")


def fetch_stale_priority_issues(
    api_key: str,
    team_ids: list[str],
    stale_hours: int = 48,
    *,
    max_backlog_age: timedelta | None = None,
) -> IssueBatch:
    """Fetch high-priority/urgent active issues that have gone stale.

    An issue is stale if updatedAt is older than stale_hours ago.
    If set, max_backlog_age excludes backlog and unstarted issues older than that.
    Rows are still available if a team read fails, with coverage_complete=False.
    """
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=stale_hours)
    all_stale: list[tuple[dict[str, Any], bool]] = []
    complete = True

    for team_id in team_ids:
        cursor = None
        seen_cursors: set[str] = set()
        team_complete = False
        while True:
            variables: dict[str, Any] = {"teamId": team_id, "first": 50}
            if cursor:
                variables["cursor"] = cursor
            result = _graphql(api_key, _STALE_PRIORITY_QUERY, variables)
            issues_data = result.get("issues") if isinstance(result, dict) else None
            if not isinstance(issues_data, dict):
                break
            nodes = issues_data.get("nodes")
            if not isinstance(nodes, list) or not all(isinstance(node, dict) for node in nodes):
                break
            for issue in nodes:
                updated = issue.get("updatedAt", "")
                if not updated:
                    continue
                try:
                    updated_dt = datetime.fromisoformat(
                        updated.replace("Z", "+00:00")
                    )
                    if updated_dt < cutoff:
                        age = now - updated_dt
                        state = issue.get("state") or {}
                        old_backlog = (
                            max_backlog_age is not None
                            and age > max_backlog_age
                            and _is_backlog(state)
                        )
                        assignee = issue.get("assignee") or {}
                        item = {
                            "identifier": issue.get("identifier", ""),
                            "title": issue.get("title", ""),
                            "priority": issue.get("priority", 0),
                            "priority_name": _PRIORITY_NAMES.get(
                                issue.get("priority", 0), "Unknown"
                            ),
                            "state": state.get("name", ""),
                            "assignee_name": (
                                assignee.get("displayName")
                                or assignee.get("name")
                                or None
                            ),
                            "labels": [
                                n.get("name", "")
                                for n in issue.get("labels", {}).get("nodes", [])
                            ],
                            "updated_at": updated,
                            "hours_stale": round(age.total_seconds() / 3600, 1),
                            "url": issue.get("url", ""),
                        }
                        all_stale.append((item, old_backlog))
                except (ValueError, TypeError):
                    continue
            page_info = issues_data.get("pageInfo")
            if not isinstance(page_info, dict):
                break
            has_next = page_info.get("hasNextPage")
            if has_next is False:
                team_complete = True
                break
            if has_next is not True:
                break
            cursor = page_info.get("endCursor")
            if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
                break
            seen_cursors.add(cursor)
        if not team_complete:
            complete = False

    # Deduplicate by identifier (same issue may appear from multiple teams)
    seen: set[str] = set()
    deduped = IssueBatch([], coverage_complete=complete)
    for item, old_backlog in all_stale:
        ident = item["identifier"]
        if ident not in seen:
            seen.add(ident)
            # The first occurrence still wins even when it is filtered out.
            if not old_backlog:
                deduped.append(item)

    # Sort by staleness descending
    deduped.sort(key=lambda x: x["hours_stale"], reverse=True)
    return deduped


def _assignee_matches(issue: dict[str, Any], member_name: str) -> bool:
    """Require a nonblank, whole-name match on either assignee field.

    Use the same lowercase comparison as the history search. Full case
    folding would also merge distinct spellings such as ß and ss.
    """
    member = member_name.strip().lower()
    assignee = issue.get("assignee")
    if not member or not isinstance(assignee, Mapping):
        return False
    for field in ("name", "displayName"):
        value = assignee.get(field)
        if isinstance(value, str) and value.strip().lower() == member:
            return True
    return False


# ---------------------------------------------------------------------------
# Quality & reliability collectors (ANALYSIS_STANDARD §1.D)
# ---------------------------------------------------------------------------

# Issue history with from/to state types, used to detect reopen transitions.
_ISSUE_HISTORY_QUERY = """
query($teamId: ID!, $assignee: String!, $first: Int!, $cursor: String) {
  issues(
    filter: {
      team: { id: { eq: $teamId } }
      or: [
        { assignee: { name: { containsIgnoreCase: $assignee } } }
        { assignee: { displayName: { containsIgnoreCase: $assignee } } }
      ]
    }
    first: $first
    after: $cursor
    orderBy: updatedAt
  ) {
    nodes {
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


def _parse_iso(ts: Any) -> datetime | None:
    """Parse an ISO8601 timestamp (optional trailing 'Z') to aware UTC datetime.
    Returns None on missing/unparseable input. Never raises."""
    if not isinstance(ts, str) or not ts.strip():
        return None
    try:
        dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        from datetime import timezone as _tz
        dt = dt.replace(tzinfo=_tz.utc)
    return dt


def _is_reopen(history_nodes: list[dict[str, Any]], since: datetime) -> bool:
    """True if any history transition went FROM a completed state BACK TO a
    non-completed state with createdAt >= since.

    A "completed" state is one whose ``type`` is ``"completed"``. The reopen is
    a transition out of completed into anything not completed (e.g. started,
    unstarted, backlog, triage).
    """
    if not history_nodes:
        return False
    if since.tzinfo is None:
        from datetime import timezone as _tz
        since = since.replace(tzinfo=_tz.utc)

    for node in history_nodes:
        if not isinstance(node, dict):
            continue
        from_state = node.get("fromState") or {}
        to_state = node.get("toState") or {}
        from_type = (from_state.get("type") or "").lower()
        to_type = (to_state.get("type") or "").lower()
        if from_type != "completed" or to_type == "completed":
            continue
        # toState must exist (an actual destination state) to count as a reopen.
        if not to_state:
            continue
        created = _parse_iso(node.get("createdAt"))
        if created is None or created < since:
            continue
        return True
    return False


def count_reopened(
    api_key: str, team_id: str, member_name: str, since: datetime
) -> int:
    """Count issues assigned to ``member_name`` that were reopened (transitioned
    out of a completed state back to non-completed) at or after ``since``.

    Reopened/recurring issues are the heaviest quality signal (§1.D). On any API
    error this returns 0 and never raises.
    """
    member_name = member_name.strip()
    if not member_name:
        return 0

    count = 0
    cursor = None

    while True:
        variables: dict[str, Any] = {
            "teamId": team_id,
            "assignee": member_name,
            "first": 50,
        }
        if cursor:
            variables["cursor"] = cursor
        result = _graphql(api_key, _ISSUE_HISTORY_QUERY, variables)
        if result is None:
            break
        issues_data = result.get("issues", {}) or {}
        for issue in issues_data.get("nodes", []) or []:
            if not _assignee_matches(issue, member_name):
                continue
            history = (issue.get("history") or {}).get("nodes", []) or []
            if _is_reopen(history, since):
                count += 1
        page_info = issues_data.get("pageInfo", {}) or {}
        if page_info.get("hasNextPage") and page_info.get("endCursor"):
            cursor = page_info["endCursor"]
        else:
            break

    return count


def bug_share(issues: list[dict[str, Any]]) -> float:
    """Fraction (0..1) of issues with a label whose name contains 'bug'
    (case-insensitive). 0.0 if the list is empty.
    """
    if not issues:
        return 0.0
    bug_count = 0
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        labels = (issue.get("labels") or {}).get("nodes", []) or []
        for label in labels:
            name = (label.get("name") or "") if isinstance(label, dict) else ""
            if "bug" in name.lower():
                bug_count += 1
                break
    return bug_count / len(issues)
