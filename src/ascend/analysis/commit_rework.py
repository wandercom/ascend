"""Rework per 100 distinct original commits (ANALYSIS_STANDARD.md §10.2)."""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any, Iterable, Mapping

from ascend.worktime import parse_instant

_FOLLOW_UP = timedelta(days=14)
_Instant = datetime | str | int | float


def _utc(value: object) -> datetime:
    """Use elapsed time even when a local clock changes during follow-up."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    if type(value) is int or type(value) is float:
        return datetime.fromtimestamp(value, UTC)
    moment = parse_instant(value)
    if moment is None:
        raise ValueError("Expected a datetime, ISO timestamp or Unix seconds")
    return moment


def _original_id(commit: Mapping[str, Any]) -> str:
    identity = commit.get("commit_id", commit.get("hash"))
    if not isinstance(identity, str) or not identity.strip():
        raise ValueError("Each original needs a full commit ID")
    identity = identity.strip().lower()
    # The collector's display hash is abbreviated. Only Git's full SHA-1
    # or SHA-256 object names can substitute for an explicit commit_id.
    if "commit_id" not in commit and len(identity) not in (40, 64):
        raise ValueError("Expected a full Git hash, not a display abbreviation")
    return identity


def _file_keys(commit: Mapping[str, Any]) -> Iterable[tuple[str, str]]:
    repo = commit.get("repo")
    if not isinstance(repo, str) or not repo:
        raise ValueError("Expected a non-empty repository name")
    files = commit.get("paths", commit.get("files", commit.get("path")))
    if isinstance(files, str):
        files = [files]
    for entry in files or ():
        if isinstance(entry, (tuple, list)):
            path, _added, _deleted = entry
        else:
            path = entry
        if not isinstance(path, str) or not path:
            raise ValueError("Expected a non-empty repository path")
        yield repo, path


def commit_rework_rate(
    commits: Iterable[Mapping[str, Any]],
    author: str,
    period_start: _Instant,
    period_end: _Instant,
    history_through: _Instant | None,
) -> dict:
    """Count one author's originals in [period_start, period_end) repaired by others.

    Supply commits in any order, including fixes after the period. Each needs
    a full ``commit_id`` (or full ``hash``), ``author`` (or resolved ``handle``),
    ``repo``, ``paths`` (or ``files`` or a single ``path``), ``at`` (or Unix ``ts``)
    and a boolean ``is_fix``. Times can be datetimes, ISO strings or Unix
    seconds. Offset-free times are UTC.

    A resolved handle takes precedence over the author name. Compare authors
    case-insensitively and ignore unidentified authors. A fix must touch the
    same repo and path strictly later and within 14 elapsed days.

    ``history_through`` is the last instant of continuous coverage, inclusive.
    The numerator counts distinct originals with an observed repair, even
    when coverage is incomplete or unknown (None).
    The rate per 100 is None with a follow-up gap or no originals.
    """
    start, end = _utc(period_start), _utc(period_end)
    through = _utc(history_through) if history_through is not None else None
    author = author.strip().lower()
    originals: dict[str, tuple[datetime, set[tuple[str, str]]]] = {}
    fixes: dict[tuple[str, str], list[datetime]] = defaultdict(list)

    for commit in commits:
        handle = (commit.get("handle") or commit.get("author") or "").strip().lower()
        if not handle:
            continue
        timestamp = commit.get("at", commit.get("ts"))
        if handle == author:
            at = _utc(timestamp)
            if not start <= at < end:
                continue
            commit_id = _original_id(commit)
            # A mirrored commit counts once, but a fix can land in either repo.
            original_at, files = originals.setdefault(commit_id, (at, set()))
            if original_at != at:
                raise ValueError("Conflicting times for the same commit ID")
            files.update(_file_keys(commit))
        elif commit.get("is_fix") is True:
            at = _utc(timestamp)
            if at <= start or at - end >= _FOLLOW_UP:
                continue
            for key in _file_keys(commit):
                fixes[key].append(at)

    for fix_times in fixes.values():
        fix_times.sort()

    numerator = 0
    gap = None
    for at, files in originals.values():
        if through is None or through - at < _FOLLOW_UP:
            gap = "incomplete_follow_up"
        for key in files:
            times = fixes.get(key)
            if not times:
                continue
            # The first strictly later fix decides this file for every original
            # independently, regardless of intervening edits.
            i = bisect_right(times, at)
            if i < len(times) and times[i] - at <= _FOLLOW_UP:
                numerator += 1
                break

    denominator = len(originals)
    return {
        "numerator": numerator,
        "denominator": denominator,
        "rate": 100 * numerator / denominator if denominator and not gap else None,
        "gap": gap,
    }
