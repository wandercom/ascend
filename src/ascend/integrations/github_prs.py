"""Complete pull-request reads through the capped ``gh pr list``.

One request returns at most 100 rows, so a reply of 100 rows is never taken
as complete: the time range is split and read again until every part is
below the limit. A range of one second that is still capped cannot be split,
and the read is reported incomplete, naming the repository.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from pydantic import BaseModel

from ascend.integrations import github
from ascend.sync_windows import Window
from ascend.worktime import parse_instant

FIELDS = (
    "number,title,author,state,createdAt,updatedAt,mergedAt,closedAt,"
    "reviewDecision,latestReviews,mergedBy,url"
)
LIMIT = 100
_ONE_SECOND = timedelta(seconds=1)
# Nothing on GitHub was created before GitHub existed.
_EARLIEST = datetime(2008, 1, 1, tzinfo=timezone.utc)
# fromisoformat assumes midnight for a bare calendar or week date and can
# mistake an offset for a clock. Require an explicit hour after the date.
_DATE_AND_HOUR = re.compile(
    r"(?:\d{4}-?\d{2}-?\d{2}|\d{4}-?W\d{2}(?:-?\d)?)"
    r"[^Z+-]\d{2}"
)


class PullRead(BaseModel):
    """Raw ``gh`` pull-request rows for one repository and how the read went."""

    repo_slug: str
    merged: list[dict[str, Any]] = []
    open: list[dict[str, Any]] = []
    status: str = "complete"  # complete | incomplete | failed
    reason: Optional[str] = None


class _ReadFailed(Exception):
    """A ``gh`` request failed or returned something unreadable."""


def _stamp(moment: datetime) -> str:
    """Search timestamp: ISO-8601 without an offset, which GitHub reads as UTC."""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _whole_second(moment: datetime) -> datetime:
    return moment.astimezone(timezone.utc).replace(microsecond=0)


def _invalid_constant(value: str) -> None:
    """Reject the non-JSON numbers NaN and Infinity accepted by Python's decoder."""
    raise ValueError(f"invalid JSON number: {value}")


def _check_merge_time(row: dict[str, Any]) -> None:
    """A merged row needs a time the exact window filter can read."""
    value = row.get("mergedAt")
    stamp = value.strip() if isinstance(value, str) else ""
    try:
        merged_at = parse_instant(stamp) if _DATE_AND_HOUR.match(stamp) else None
    except OverflowError:  # converting to UTC would exceed the datetime range
        merged_at = None
    if merged_at is None:
        number = row.get("number")
        label = f" #{number}" if type(number) is int else ""
        raise _ReadFailed(f"missing or unreadable mergedAt for merged pull request{label}")


def _list(repo_slug: str, state: str, search: Optional[str]) -> list[dict[str, Any]]:
    cmd = ["gh", "pr", "list", "--repo", repo_slug, "--json", FIELDS, "--state", state]
    if search:
        cmd += ["--search", search]
    cmd += ["--limit", str(LIMIT)]
    stdout, stderr, rc = github._run_cmd(cmd)
    if rc != 0:
        detail = (stderr or "").strip().splitlines()
        raise _ReadFailed(f"gh pr list failed: {(detail[0] if detail else 'no output')[:160]}")
    try:
        rows = json.loads(stdout, parse_constant=_invalid_constant)
    except (TypeError, ValueError, RecursionError) as exc:
        raise _ReadFailed("gh pr list returned unreadable JSON") from exc
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise _ReadFailed("gh pr list returned an unexpected shape")
    if state == "merged":
        for row in rows:
            _check_merge_time(row)
    return rows


def _keep(found: dict[Any, dict[str, Any]], rows: list[dict[str, Any]]) -> None:
    """A pull request returned by two ranges is kept once."""
    for row in rows:
        found.setdefault(row.get("number") or row.get("url") or id(row), row)


def _read_range(
    repo_slug: str, state: str, qualifier: str, low: datetime, high: datetime,
    found: dict[Any, dict[str, Any]],
) -> Optional[str]:
    """Read ``qualifier:low..high`` (both ends inclusive), splitting while capped.

    Returns None when the range was read completely, else why it was not.
    """
    rows = _list(repo_slug, state, f"{qualifier}:{_stamp(low)}..{_stamp(high)}")
    _keep(found, rows)
    if len(rows) < LIMIT:
        return None
    if low >= high:
        return (
            f"{repo_slug}: {state} pull requests still capped at {LIMIT} for "
            f"{qualifier}:{_stamp(low)} (one second); cannot split further"
        )
    middle = low + timedelta(seconds=int((high - low).total_seconds()) // 2)
    return (
        _read_range(repo_slug, state, qualifier, low, middle, found)
        or _read_range(repo_slug, state, qualifier, middle + _ONE_SECOND, high, found)
    )


def _read_edge(
    repo_slug: str, state: str, search: str, found: dict[Any, dict[str, Any]],
) -> Optional[str]:
    """Read an open-ended range that cannot be split."""
    rows = _list(repo_slug, state, search)
    _keep(found, rows)
    if len(rows) < LIMIT:
        return None
    return f"{repo_slug}: {state} pull requests still capped at {LIMIT} for {search}"


def _read_open(
    repo_slug: str, run_start: datetime, found: dict[Any, dict[str, Any]],
) -> Optional[str]:
    rows = _list(repo_slug, "open", None)
    _keep(found, rows)
    if len(rows) < LIMIT:
        return None
    latest = _whole_second(run_start)
    return (
        _read_edge(repo_slug, "open", f"created:<{_stamp(_EARLIEST)}", found)
        or _read_range(repo_slug, "open", "created", _EARLIEST, latest, found)
        or _read_edge(repo_slug, "open", f"created:>{_stamp(latest)}", found)
    )


def read_pull_requests(repo_slug: str, window: Window, run_start: datetime) -> PullRead:
    """Read every pull request merged in ``window`` and every open one.

    Merged rows are a superset to the second; the caller keeps those whose
    merge time is inside the window.
    """
    merged: dict[Any, dict[str, Any]] = {}
    opened: dict[Any, dict[str, Any]] = {}
    try:
        reason = _read_range(
            repo_slug, "merged", "merged",
            _whole_second(window.since), _whole_second(window.until), merged,
        ) or _read_open(repo_slug, run_start, opened)
    except _ReadFailed as exc:
        return PullRead(repo_slug=repo_slug, status="failed", reason=f"{repo_slug}: {exc}")
    return PullRead(
        repo_slug=repo_slug, merged=list(merged.values()), open=list(opened.values()),
        status="incomplete" if reason else "complete", reason=reason,
    )
