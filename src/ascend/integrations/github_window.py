"""One GitHub read per run, kept as timed events.

Commits come from one ``git log`` per repository and pull requests from the
complete ``gh pr list`` read. Every event keeps its own time, so the caller
can bucket a long window into days locally instead of asking again per day.

Event times: a commit counts at its author date (the date shown for it), a
merged pull request at its merge time, a review at the time it was submitted.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel

from ascend.config import GIT_LOG_TIMEOUT_SECONDS, GIT_WORKERS
from ascend.integrations import git_history, github
from ascend.integrations.github_prs import read_pull_requests
from ascend.sync_windows import Window
from ascend.worktime import parse_instant

# Rework direction looks back 14 days from a fix for the prior toucher, so the
# log is read that much earlier than the window (plus a day: git reads a bare
# timestamp as local time).
_CONTEXT = timedelta(seconds=github._REWORK_WINDOW_SECONDS) + timedelta(days=1)
_REVIEW_STATES = ("APPROVED", "CHANGES_REQUESTED", "COMMENTED")
_MAX_REASONS = 5


class GithubRead(BaseModel):
    """Everything one run read from GitHub, as events with their own times."""

    status: str = "complete"  # complete | incomplete | failed
    reason: Optional[str] = None
    window: Window
    handles: list[str] = []
    commits: list[dict[str, Any]] = []      # handle, hash, at, repo, author, message, date, files
    coauthored: list[dict[str, Any]] = []   # handle, at
    touches: list[dict[str, Any]] = []      # repo, path, at, handle
    rework: list[dict[str, Any]] = []       # at, fixer, fixed
    merged: list[dict[str, Any]] = []       # pr, at, created
    open: list[dict[str, Any]] = []         # pr, updated
    reviews: list[dict[str, Any]] = []      # reviewer, at, repo


def _instant(epoch: int) -> Optional[datetime]:
    return datetime.fromtimestamp(epoch, timezone.utc) if epoch else None


def read_github(
    members: list[dict[str, Any]], repos_dir: str, github_org: str,
    window: Window, run_start: datetime, *,
    log_timeout: int = GIT_LOG_TIMEOUT_SECONDS, workers: int = GIT_WORKERS,
) -> GithubRead:
    """Read commits and pull requests for ``window`` across every repository.

    ``workers`` repositories are fetched, then have their history read, at
    the same time; one history read is given up after ``log_timeout`` seconds.
    """
    read = GithubRead(window=window)
    read.handles = sorted({m["github"] for m in members if m.get("github")})
    handles = set(read.handles)
    root = Path(repos_dir)
    if not root.exists():
        return _failed(read, f"repos_dir not found: {repos_dir}")
    repos = sorted(e for e in root.iterdir() if e.is_dir() and (e / ".git").exists())
    if not repos:
        return _failed(read, f"no repositories with a .git directory under {repos_dir}")

    email_to_handle = {
        str(m[key]).lower(): m["github"]
        for m in members if m.get("github")
        for key in ("email", "personal_email") if m.get(key)
    }
    problems: list[tuple[str, str]] = []  # (status, reason)

    def fetch(repo: Path) -> bool:
        _, _, rc = github._run_cmd(["git", "-C", str(repo), "fetch", "--all", "-q"], timeout=30)
        return rc == 0

    workers = max(1, workers)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for repo, fetched in zip(repos, pool.map(fetch, repos)):
            if not fetched:
                problems.append((
                    "incomplete", f"{repo.name}: git fetch failed; local history may be stale",
                ))

    # A review in a backfill can belong to a pull request that merged later.
    pull_window = window
    if not window.empty and window.until < run_start:
        pull_window = Window(since=window.since, until=run_start)

    since_text = (window.since - _CONTEXT).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    touch_index: dict[tuple[str, str], list[tuple[int, Optional[str], bool]]] = defaultdict(list)
    seen_commit: set[tuple[str, str]] = set()
    seen_coauthor: set[tuple[str, str]] = set()

    # Histories are read in parallel and folded here, on this thread, in
    # repository-name order: the first repository in that order keeps a commit.
    with contextlib.closing(git_history.read_histories(
        repos, since_text, limit=log_timeout, workers=workers,
    )) as histories:
        for repo, history in zip(repos, histories):
            if history.status != "complete":
                problems.append((history.status, history.reason or f"{repo.name}: git log failed"))
            for record in history.records:
                _take_commit(
                    read, record, repo.name, handles, email_to_handle,
                    touch_index, seen_commit, seen_coauthor,
                )
            pulls = read_pull_requests(f"{github_org}/{repo.name}", pull_window, run_start)
            if pulls.status != "complete":
                problems.append((pulls.status, pulls.reason or f"{pulls.repo_slug}: read not complete"))
            if pulls.status != "failed":
                _take_pulls(read, pulls.merged, pulls.open, repo.name, handles)

    read.rework = _rework_events(touch_index)
    read.touches = [
        {"repo": repo, "path": path, "at": _instant(at), "handle": handle}
        for (repo, path), events in touch_index.items()
        for at, handle, _ in events
    ]
    if problems:
        read.status = "failed" if any(s == "failed" for s, _ in problems) else "incomplete"
        # Failures first, so the listed entries explain a failed status; the
        # sort is stable, so each kind keeps the order it was found in.
        problems.sort(key=lambda problem: problem[0] != "failed")
        reasons = [reason for _, reason in problems]
        extra = len(reasons) - _MAX_REASONS
        read.reason = "; ".join(reasons[:_MAX_REASONS]) + (f"; and {extra} more" if extra > 0 else "")
    return read


def _failed(read: GithubRead, reason: str) -> GithubRead:
    read.status, read.reason = "failed", reason
    return read


def _take_commit(
    read: GithubRead, record: dict[str, Any], repo: str, handles: set[str],
    email_to_handle: dict[str, str],
    touch_index: dict[tuple[str, str], list[tuple[int, Optional[str], bool]]],
    seen_commit: set[tuple[str, str]], seen_coauthor: set[tuple[str, str]],
) -> None:
    commit_id = record["hash"]
    short = commit_id[:8]
    at = _instant(record.get("ts", 0))
    handle = github._match_handle(
        record["author_name"], record["author_email"], handles, email_to_handle,
    )
    if handle and (handle, commit_id) not in seen_commit:
        seen_commit.add((handle, commit_id))
        read.commits.append({
            "handle": handle, "hash": short, "at": at, "repo": repo,
            "author": record["author_name"], "message": record["message"],
            "date": record["date"], "files": record.get("files", []),
        })
    if record.get("files"):
        is_fix = bool(github._FIXY.search(record.get("message") or ""))
        for path, _added, _deleted in record["files"]:
            touch_index[(repo, path)].append((record.get("ts", 0), handle, is_fix))
    for name, email in github._parse_coauthors(record["body"]):
        other = github._match_handle(name, email, handles, email_to_handle)
        if other and other != handle and (other, commit_id) not in seen_coauthor:
            seen_coauthor.add((other, commit_id))
            read.coauthored.append({"handle": other, "at": at})


def _take_pulls(
    read: GithubRead, merged: list[dict[str, Any]], opened: list[dict[str, Any]],
    repo: str, handles: set[str],
) -> None:
    for raw_rows, is_merged in ((merged, True), (opened, False)):
        parsed = github._parse_pr_list(json.dumps(raw_rows))
        for raw, pr in zip(raw_rows, parsed):
            pr = {**pr, "repo": repo, "updated_at": raw.get("updatedAt") or ""}
            merged_at = parse_instant(raw.get("mergedAt"))
            created = parse_instant(raw.get("createdAt"))
            updated = parse_instant(raw.get("updatedAt"))
            if not is_merged:
                read.open.append({"pr": pr, "updated": updated})
            elif read.window.contains(merged_at):
                read.merged.append({"pr": pr, "at": merged_at, "created": created})
            # A review without its own time counts when the pull request merged,
            # or when it last changed while still open.
            fallback = merged_at if is_merged else (updated or created)
            for review in raw.get("latestReviews") or []:
                author = review.get("author") if isinstance(review, dict) else None
                login = author.get("login", "") if isinstance(author, dict) else ""
                if (
                    login in handles and login != pr["author"]
                    and not github._is_review_bot(login)
                    and (review.get("state") or "").upper() in _REVIEW_STATES
                ):
                    read.reviews.append({
                        "reviewer": login, "repo": repo,
                        "at": parse_instant(review.get("submittedAt")) or fallback,
                    })


def _rework_events(
    touch_index: dict[tuple[str, str], list[tuple[int, Optional[str], bool]]],
) -> list[dict[str, Any]]:
    """Each repair of someone else's recent work, timed at the repair.

    Same rule as the roster-wide tally: the nearest prior toucher of the file
    within 14 days; self-repair counts for nobody.
    """
    found: list[dict[str, Any]] = []
    for events in touch_index.values():
        events.sort(key=lambda e: e[0])
        for i, (at, handle, is_fix) in enumerate(events):
            if not is_fix or i == 0:
                continue
            prev_at, prev_handle, _ = events[i - 1]
            if (
                at - prev_at <= github._REWORK_WINDOW_SECONDS
                and prev_handle is not None and prev_handle != handle
            ):
                found.append({"at": _instant(at), "fixer": handle, "fixed": prev_handle})
    return found
