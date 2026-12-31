"""Per-member figures for one slice of a GitHub read.

Event counts are taken from the events whose own time is inside the slice.
Derived figures (cycle-time percentile, line ratio, review reach) are computed
from that slice's events, and their ingredients are kept beside them so a day
stored as several slices merges to the same figure as a day stored as one.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any

from ascend.integrations import codestats, github
from ascend.integrations.github_window import GithubRead
from ascend.sync_windows import Window

_ROTTING_SECONDS = 7 * 86400


def _blank() -> dict[str, Any]:
    return {
        "commits_count": 0, "prs_merged": 0, "reviews_given": 0, "coauthored_commits": 0,
        "pr_cycle_p85_hours": 0.0, "pr_cycle_hours": [],
        "prod_lines_added": 0, "prod_lines_deleted": 0, "test_lines_added": 0,
        "generated_lines_added": 0, "test_ratio": 0.0,
        "fixed_by_others": 0, "fixes_others": 0,
        "foundation_files": 0, "files_touched": 0,
        "reviews_cross_repo": 0, "review_avg_criticality": 0.0,
        "review_criticality_sum": 0.0, "review_repos": {},
        "prs_merged_without_human_approval": 0,
    }


def slice_metrics(read: GithubRead, window: Window) -> dict[str, dict[str, Any]]:
    """Event-derived metrics per GitHub handle for ``window``."""
    out = {handle: _blank() for handle in read.handles}
    lines = {handle: codestats.empty_line_stats() for handle in read.handles}
    review_repos: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    for commit in read.commits:
        if window.contains(commit["at"]):
            out[commit["handle"]]["commits_count"] += 1
            for path, added, deleted in commit["files"]:
                codestats.accumulate(lines[commit["handle"]], path, added, deleted)
    for event in read.coauthored:
        if window.contains(event["at"]):
            out[event["handle"]]["coauthored_commits"] += 1
    for event in read.merged:
        author = event["pr"].get("author", "")
        if author in out and window.contains(event["at"]):
            metrics = out[author]
            metrics["prs_merged"] += 1
            if event["pr"].get("human_approvals", 0) == 0:
                metrics["prs_merged_without_human_approval"] += 1
            if event["created"] is not None and event["at"] >= event["created"]:
                metrics["pr_cycle_hours"].append(
                    round((event["at"] - event["created"]).total_seconds() / 3600.0, 4)
                )
    for review in read.reviews:
        if window.contains(review["at"]):
            metrics = out[review["reviewer"]]
            metrics["reviews_given"] += 1
            review_repos[review["reviewer"]][review["repo"]] += 1
            metrics["review_criticality_sum"] += github._CRIT_WEIGHT.get(
                github._criticality_of(review["repo"]), 2.0
            )
    for event in read.rework:
        if window.contains(event["at"]):
            if event["fixed"] in out:
                out[event["fixed"]]["fixed_by_others"] += 1
            if event["fixer"] in out:
                out[event["fixer"]]["fixes_others"] += 1

    touched: dict[tuple[str, str], list[tuple[datetime, Any]]] = defaultdict(list)
    for touch in read.touches:
        if window.contains(touch["at"]):
            touched[(touch["repo"], touch["path"])].append((touch["at"], touch["handle"]))
    for events in touched.values():
        events.sort(key=lambda e: e[0])
        authors = [handle for _, handle in events if handle]
        if authors and authors[0] in out:
            out[authors[0]]["files_touched"] += 1
            if len(set(authors)) > 1:
                out[authors[0]]["foundation_files"] += 1

    for handle, metrics in out.items():
        stats = lines[handle]
        metrics["prod_lines_added"] = stats["prod_added"]
        metrics["prod_lines_deleted"] = stats["prod_deleted"]
        metrics["test_lines_added"] = stats["test_added"]
        metrics["generated_lines_added"] = stats["generated_added"]
        metrics["test_ratio"] = codestats.test_ratio(stats)
        metrics["pr_cycle_p85_hours"] = github._percentile(metrics["pr_cycle_hours"], 85.0)
        repos = review_repos.get(handle)
        if repos:
            metrics["review_repos"] = dict(repos)
            home = max(repos, key=lambda name: repos[name])
            metrics["reviews_cross_repo"] = sum(n for name, n in repos.items() if name != home)
            metrics["review_avg_criticality"] = round(
                metrics["review_criticality_sum"] / metrics["reviews_given"], 2
            )
    return out


def readings(read: GithubRead, run_start: datetime) -> dict[str, dict[str, Any]]:
    """Point-in-time readings per handle, as of the run start."""
    out = {
        handle: {"open_prs": 0, "prs_opened": 0, "stale_hours": 0.0, "rotting_prs": 0}
        for handle in read.handles
    }
    for event in read.open:
        author = event["pr"].get("author", "")
        if author not in out:
            continue
        out[author]["open_prs"] += 1
        out[author]["prs_opened"] += 1
        if event["updated"] is not None:
            idle = (run_start - event["updated"]).total_seconds()
            if idle > 0:
                out[author]["stale_hours"] += idle / 3600.0
            if idle >= _ROTTING_SECONDS:
                out[author]["rotting_prs"] += 1
    return out


def member_activity(read: GithubRead, window: Window) -> dict[str, dict[str, Any]]:
    """Per-handle activity in ``window`` in the shape ``sync-github`` prints."""
    figures = slice_metrics(read, window)
    result: dict[str, dict[str, Any]] = {}
    for handle in read.handles:
        result[handle] = {
            "error": read.reason if read.status == "failed" else None,
            "commits": [
                {"hash": c["hash"], "author": c["author"], "message": c["message"],
                 "date": c["date"], "repo": c["repo"]}
                for c in read.commits
                if c["handle"] == handle and window.contains(c["at"])
            ],
            "prs": {
                "open": [e["pr"] for e in read.open if e["pr"].get("author") == handle],
                "merged": [
                    e["pr"] for e in read.merged
                    if e["pr"].get("author") == handle and window.contains(e["at"])
                ],
            },
            "coverage_complete": read.status == "complete",
            **{
                k: v for k, v in figures[handle].items()
                if k not in ("pr_cycle_hours", "review_repos")
            },
        }
    return result
