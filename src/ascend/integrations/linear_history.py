"""Linear sync requires an explicit last history page for each member and team."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from ascend.integrations import linear, linear_window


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
    member_lower = member_name.lower()
    cursor: Optional[str] = None
    seen_cursors: set[str] = set()
    while True:
        variables: dict[str, Any] = {
            "teamId": team_id, "assignee": member_name, "after": after, "first": 50,
        }
        if cursor is not None:
            variables["cursor"] = cursor
        result = linear._graphql(api_key, linear_window._HISTORY_QUERY, variables)
        data = result.get("issues") if isinstance(result, dict) else None
        if not isinstance(data, dict):
            return "missing or invalid issues response"
        nodes = data.get("nodes")
        if not isinstance(nodes, list):
            return "missing or invalid issue list"
        for issue in nodes:
            if not isinstance(issue, dict) or not linear._assignee_matches(issue, member_lower):
                continue
            key = issue.get("id") or issue.get("identifier") or id(issue)
            for node in (issue.get("history") or {}).get("nodes") or []:
                at = linear_window._reopened_at(node)
                if at is not None:
                    found.add((key, at))

        page = data.get("pageInfo")
        if not isinstance(page, dict):
            return "missing or invalid pageInfo"
        has_next = page.get("hasNextPage")
        if has_next is False:
            return None
        if has_next is not True:
            return "missing or invalid hasNextPage"
        next_cursor = page.get("endCursor")
        if next_cursor is None:
            return "missing endCursor"
        if not isinstance(next_cursor, str):
            return "invalid endCursor (expected a string)"
        if not next_cursor.strip():
            return "blank endCursor"
        if next_cursor in seen_cursors:
            return "repeated endCursor"
        seen_cursors.add(next_cursor)
        cursor = next_cursor
