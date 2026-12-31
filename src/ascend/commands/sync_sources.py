"""The four sync sources: read a window, report it, move the watermark.

Each source (github, linear, slack, snapshots) has its own stored watermark.
A run reads ``[watermark, run start)`` for each, and a watermark moves only
when that source's read was complete. One source failing never stops another
from running or from moving its own watermark.
"""

from __future__ import annotations

import os
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone, tzinfo
from typing import Any, Callable, Optional

from pydantic import BaseModel, ConfigDict

from ascend import clock
from ascend.integrations import (
    github_metrics, linear, linear_history, linear_window, window_snapshot,
)
from ascend.integrations.github_window import GithubRead, read_github
from ascend.integrations.linear_window import LinearRead, linear_setup
from ascend.sync_state import advance_watermark, get_watermark
from ascend.sync_windows import Window, WindowRequest, plan_window, read_request
from ascend.worktime import iso_utc, parse_instant, workspace_zone

_ROSTER_SQL = (
    "SELECT id, name, github, email, personal_email, "
    "status IN ('active', 'pip', 'needs_attention') AS is_current FROM members"
)


class SourceReport(BaseModel):
    """How one source's run went, as printed and as ``--json`` carries it."""

    status: str  # complete | incomplete | failed | not_configured
    window: Window
    watermark: Optional[datetime] = None  # the value after the run
    watermark_moved: bool = False
    reason: Optional[str] = None

    def as_json(self) -> dict[str, Any]:
        return {
            "status": self.status, "window": self.window.as_json(),
            "watermark": iso_utc(self.watermark),
            "watermark_moved": self.watermark_moved, "reason": self.reason,
        }

    def line(self, name: str) -> str:
        """One summary line: the source name, its status word, what it covered."""
        mark = iso_utc(self.watermark) or "never synced"
        kept = f"watermark moved to {mark}" if self.watermark_moved else f"watermark kept ({mark})"
        text = (
            f"  {name}: {self.status} — window {iso_utc(self.window.since)} "
            f"to {iso_utc(self.window.until)}; {kept}"
        )
        return f"{text}; {self.reason}" if self.reason else text


class SyncRun(BaseModel):
    """One invocation: its start time, what was asked, and who it covers."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    conn: sqlite3.Connection
    config: Any
    zone: Optional[tzinfo]
    run_start: datetime
    request: WindowRequest
    roster: list[dict[str, Any]]
    excluded_names: list[str] = []
    member: Optional[dict[str, Any]] = None
    member_filter: Optional[str] = None

    @property
    def member_missing(self) -> Optional[str]:
        if self.member_filter and self.member is None:
            return f"member '{self.member_filter}' not found"
        return None

    def window(self, source: str) -> Window:
        return plan_window(
            self.request, get_watermark(self.conn, source), self.run_start,
            self.config.default_lookback_hours,
        )


def start_run(
    get_conn: Callable[[], sqlite3.Connection], config: Any, *, hours: Optional[int],
    since_text: Optional[str], member_filter: Optional[str],
    resolve_member: Callable[[str, sqlite3.Connection], Optional[dict]],
) -> SyncRun:
    """Validate first because opening the database can create or upgrade it."""
    zone = workspace_zone(config)
    run_start = clock.now()
    request = read_request(hours, since_text, run_start, zone)
    conn = get_conn()
    try:
        # Freeze both the roster and the names that rule out false Linear matches.
        roster = []
        excluded_names = []
        for row in conn.execute(_ROSTER_SQL):
            entry = dict(row)
            if entry.pop("is_current"):
                roster.append(entry)
            else:
                excluded_names.append(entry["name"])
        member = resolve_member(member_filter, conn) if member_filter else None
        return SyncRun(
            conn=conn, config=config, zone=zone, run_start=run_start, request=request,
            roster=roster, excluded_names=excluded_names, member=member, member_filter=member_filter,
        )
    except BaseException:
        conn.close()
        raise


def settle(
    run: SyncRun, source: str, window: Window, status: str, reason: Optional[str],
) -> SourceReport:
    """Decide the watermark for one source and commit its part of the run."""
    before = get_watermark(run.conn, source)
    notes = [reason] if reason else []
    moved = False
    if status == "complete":
        if run.member_filter:
            notes.append("limited to one member, so the roster was not covered")
        elif before is not None and window.since > before:
            notes.append(
                f"window starts after the watermark; {iso_utc(before)} to "
                f"{iso_utc(window.since)} is still uncovered"
            )
        else:
            moved = advance_watermark(run.conn, source, window.until)
    run.conn.commit()
    return SourceReport(
        status=status, window=window, watermark=get_watermark(run.conn, source),
        watermark_moved=moved, reason="; ".join(notes) or None,
    )


def _crashed(exc: Exception) -> str:
    return f"unexpected error: {type(exc).__name__}: {str(exc)[:160]}"


# -- Provider reads (one per run, shared by the sources that need them) --

def _github_members(roster: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Only an address unique to one handle can override an author or coauthor name."""
    members = [m.copy() for m in roster if m.get("github")]
    owners: dict[str, set[str]] = defaultdict(set)
    fields = ("email", "personal_email")
    for member in members:
        for key in fields:
            address = str(member.get(key) or "").strip().lower()
            member[key] = address or None
            if address:
                owners[address].add(member["github"])
    # Leave shared addresses to the reader's handle and noreply matching rules.
    for member in members:
        for key in fields:
            if member[key] and len(owners[member[key]]) > 1:
                member[key] = None
    return members


def github_read(run: SyncRun, window: Window) -> GithubRead:
    """Read GitHub once for ``window``, for the whole roster."""
    if run.member_missing:
        return GithubRead(window=window, status="failed", reason=run.member_missing)
    try:
        return read_github(
            _github_members(run.roster),
            str(run.config.repos_dir), run.config.github_org, window, run.run_start,
            log_timeout=run.config.git_log_timeout_seconds,
            workers=run.config.git_workers,
        )
    except Exception as exc:  # one source failing must not stop the others
        return GithubRead(window=window, status="failed", reason=_crashed(exc))


def _linear_owner(issue: dict[str, Any], names: dict[str, Optional[str]]) -> Optional[str]:
    """Prefer a full roster name, then a display name, then an unambiguous substring."""
    assignee = issue.get("assignee") or {}
    name = (assignee.get("name") or "").strip().lower()
    display = (assignee.get("displayName") or "").strip().lower()
    for value in (name, display):
        if value in names:
            return names[value]
    # A shorter name inside a longer match adds no evidence for a second owner.
    matches = [key for key in names if key in name or key in display]
    if not matches:
        return None
    longest = max(matches, key=len)
    return names[longest] if all(key in longest for key in matches) else None


class _ExactName(str):
    """Prevent linear._assignee_matches from matching a second member by substring."""

    def lower(self) -> _ExactName:
        return _ExactName(super().lower())

    def __contains__(self, candidate: str) -> bool:
        return candidate == self


class _AssignedIssue(dict[str, Any]):
    """Keep the provider payload for output and match the resolved owner in every slice."""

    def __init__(self, issue: dict[str, Any], owner: str) -> None:
        name = _ExactName(owner)
        super().__init__(issue, assignee={"name": name, "displayName": name})
        self.original = issue


def _linear_history(
    api_key: str, team: str, member: str, after: str, names: dict[str, Optional[str]],
    found: set[tuple[Any, datetime]],
) -> Optional[str]:
    """Resolve the assignee before issue history is reduced to reopening times."""
    variables: dict[str, Any] = {
        "teamId": team, "assignee": member.strip(), "after": after, "first": 50,
    }
    seen: set[str] = set()
    while True:
        result = linear._graphql(api_key, linear_history._HISTORY_QUERY, variables)
        data = result.get("issues") if isinstance(result, dict) else None
        if not isinstance(data, dict):
            return "missing or invalid issues response"
        nodes = data.get("nodes")
        if not isinstance(nodes, list):
            return "missing or invalid issue list"
        for issue in nodes:
            if not isinstance(issue, dict) or _linear_owner(issue, names) != member:
                continue
            problem = linear_history._read_issue_history(api_key, issue, found)
            if problem:
                label = issue.get("identifier") or issue.get("id") or "unknown"
                return f"issue {label}: {problem}"
        cursor, problem = linear_history._next_cursor(data.get("pageInfo"), seen)
        if cursor is None:
            return problem
        variables = {**variables, "cursor": cursor}


def linear_read(run: SyncRun, window: Window) -> LinearRead:
    """Read Linear once from ``window.since`` (not_configured when it is not set up)."""
    api_key, team_ids, missing = linear_setup(run.config)
    if missing:
        return LinearRead(status="not_configured", reason=missing)
    if run.member_missing:
        return LinearRead(status="failed", reason=run.member_missing, since=window.since)
    try:
        roster = [m["name"] for m in run.roster]
        targets = [run.member["name"]] if run.member else roster
        requested = dict.fromkeys(name for name in targets if name.strip())
        # Duplicate names cannot identify one person, even in a member-only run.
        names: dict[str, Optional[str]] = {}
        for name in roster + run.excluded_names:
            key = name.strip().lower()
            if key:
                names[key] = name if key not in names else None
        teams = list(dict.fromkeys(team_ids))
        read = linear_window.read_linear(api_key, teams, [], window.since)
        read.issues = [
            _AssignedIssue(issue, owner) for issue in read.issues
            if (owner := _linear_owner(issue, names)) is not None and owner in requested
        ]
        if read.status != "complete":
            return read
        after = window.since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        for member in requested:
            found: set[tuple[Any, datetime]] = set()
            for team in teams:
                problem = _linear_history(api_key, team, member, after, names, found)
                if problem:
                    return linear_window._failed(
                        read, f"team {team}, member {member}: history pagination failed: {problem}",
                    )
            read.reopens[member] = sorted(at for _, at in found)
        return read
    except Exception as exc:
        return LinearRead(status="failed", reason=_crashed(exc), since=window.since)


def union(first: Window, second: Window) -> Window:
    return Window(since=min(first.since, second.since), until=first.until)


# -- Sources --

def github_source(run: SyncRun, read: GithubRead, window: Window) -> dict[str, Any]:
    """The ``github`` source: per-member activity in ``window``."""
    if run.member_missing:
        report = settle(run, "github", window, "failed", run.member_missing)
        return {"error": run.member_missing, "results": [], "source": report.as_json()}
    activity = github_metrics.member_activity(read, window)
    blank = {"commits": [], "prs": {"open": [], "merged": []}}
    results: list[dict[str, Any]] = []
    for member in [run.member] if run.member else run.roster:
        if not member.get("github"):
            if run.member:
                results.append({"member": member["name"], "error": "no github handle"})
            continue
        data = activity.get(member["github"]) or {
            "error": read.reason if read.status == "failed" else None, **blank,
            "coverage_complete": read.status == "complete",
        }
        results.append({"member": member["name"], "github": member["github"], **data})
    report = settle(run, "github", window, read.status, read.reason)
    return {"error": None, "results": results, "source": report.as_json()}


def linear_source(run: SyncRun, read: LinearRead, window: Window) -> dict[str, Any]:
    """The ``linear`` source: issues updated in ``window``, per member."""
    if read.status == "not_configured":
        report = settle(run, "linear", window, "not_configured", read.reason)
        return {"error": read.reason, "results": [], "source": report.as_json()}
    if run.member_missing:
        report = settle(run, "linear", window, "failed", run.member_missing)
        return {"error": run.member_missing, "results": [], "source": report.as_json()}
    results = []
    for member in [run.member] if run.member else run.roster:
        issues = []
        for issue in linear_window.member_issues(read, member["name"]):
            updated = parse_instant(issue.get("updatedAt"))
            if updated is None or window.contains(updated):
                issues.append(issue.original if isinstance(issue, _AssignedIssue) else issue)
        if issues or run.member:
            results.append({"member": member["name"], "issues": issues, "count": len(issues)})
    report = settle(run, "linear", window, read.status, read.reason)
    error = read.reason if read.status == "failed" else None
    return {"error": error, "results": results, "source": report.as_json()}


def slack_source(run: SyncRun, window: Window) -> dict[str, Any]:
    """The ``slack`` source: channel activity in ``window``."""
    from ascend.integrations.slack import fetch_channel_activity
    token = os.environ.get(run.config.slack_bot_token_env, "")
    channels = run.config.slack_channels or []
    missing = (
        f"{run.config.slack_bot_token_env} not set" if not token
        else "no slack channels configured" if not channels else None
    )
    if missing:
        report = settle(run, "slack", window, "not_configured", missing)
        return {"error": missing, "channels": [], "source": report.as_json()}
    results: list[dict[str, Any]] = []
    try:
        for channel in channels:
            results.append(
                fetch_channel_activity(token, channel, window.since, until=window.until)
            )
        failures = [f"#{c.get('channel', '?')}: {c['error']}" for c in results if c.get("error")]
        reason = "; ".join(failures) or None
    except Exception as exc:
        reason = _crashed(exc)
    report = settle(run, "slack", window, "failed" if reason else "complete", reason)
    return {"error": None, "channels": results, "source": report.as_json()}


def snapshots_source(
    run: SyncRun, github: GithubRead, linear: LinearRead, window: Window,
) -> tuple[list[dict[str, Any]], SourceReport]:
    """The ``snapshots`` source: store rows for ``window``.

    Complete only when every read it used was complete: GitHub always, Linear
    when Linear is configured. Otherwise nothing is stored for the window, so
    the later good run writes it once. Returns one result per member (each
    carrying the source report) and the report itself.
    """
    if run.member_missing:
        return [], settle(run, "snapshots", window, "failed", run.member_missing)
    members = [run.member] if run.member else run.roster
    status, reason = "complete", None
    if github.status != "complete":
        status, reason = github.status, f"github: {github.reason}"
    elif linear.status == "failed":
        status, reason = "failed", f"linear: {linear.reason}"
    results: list[dict[str, Any]] = []
    if status == "complete":
        configured = linear.status == "complete"
        try:
            results = window_snapshot.store_window(
                run.conn, members, window, run.run_start, run.zone,
                run.config.default_lookback_hours, github,
                linear if configured else None,
                linear_state="observed" if configured else "unavailable",
                notes=[] if configured else [f"linear: {linear.reason}"],
            )
        except Exception as exc:
            run.conn.rollback()
            status, reason = "failed", _crashed(exc)
    if status != "complete":
        results = window_snapshot.unstored(members, run.run_start, run.zone, reason or status)
    report = settle(run, "snapshots", window, status, reason)
    for result in results:
        result["source"] = report.as_json()
    return results, report
