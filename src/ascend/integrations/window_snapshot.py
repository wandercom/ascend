"""Store performance snapshots for a window, one row per member per slice.

A window is cut at local midnight and, per member, the time already stored
is taken out. Each remaining slice becomes one new row that records the span
it covers. Rows are only ever added: nothing here updates or deletes a row.

Event counts on a row come from the events inside its slice. Point-in-time
readings (open pull requests, staleness, issues in progress) describe the
moment of the run, so only the slice that ends at the run start carries them.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, tzinfo
from typing import Any, Optional

from ascend.integrations import github_metrics, linear_window
from ascend.integrations.github_window import GithubRead
from ascend.integrations.linear_window import LinearRead
from ascend.snapshot_days import merge_metrics, score_of
from ascend.sync_state import covered_spans, covered_spans_for_write
from ascend.sync_windows import Window, subtract, uncovered_slices
from ascend.worktime import iso_utc, local_date

_NO_LINEAR = {
    "issues_completed": 0, "issues_touched": 0, "bug_issues": 0,
    "bug_share": 0.0, "reopened": 0,
}


def blank_metrics(availability: dict[str, str]) -> dict[str, Any]:
    """Metrics for a member for whom nothing was stored in this run."""
    return {
        **github_metrics._blank(), **_NO_LINEAR,
        "source_availability": dict(availability),
    }


def unstored(
    members: list[dict[str, Any]], run_start: datetime, zone: Optional[tzinfo],
    reason: str,
) -> list[dict[str, Any]]:
    """Per-member results for a run that stored nothing, saying why."""
    day = local_date(run_start, zone).isoformat()
    results = []
    for member in members:
        availability = {
            "github": "unavailable" if member.get("github") else "skipped",
            "linear": "unavailable",
        }
        results.append({
            "member_id": member["id"], "member_name": member["name"], "date": day,
            "metrics": blank_metrics(availability), "score": 0.0,
            "errors": [reason], "rows": [],
        })
    return results


def store_window(
    conn: sqlite3.Connection, members: list[dict[str, Any]], window: Window,
    run_start: datetime, zone: Optional[tzinfo], lookback_hours: int,
    github_read: GithubRead, linear_read: Optional[LinearRead], *,
    linear_state: str = "unavailable", notes: Optional[list[str]] = None,
) -> list[dict[str, Any]]:
    """Add rows for the parts of ``window`` not yet stored, for each member.

    ``linear_read`` is None when Linear was not read; ``linear_state`` is the
    availability word recorded for it. Does not commit. Returns one result
    per member with the rows added for them.
    """
    by_slice: dict[tuple[datetime, datetime], dict[str, dict[str, Any]]] = {}
    github_now = github_metrics.readings(github_read, run_start)
    day = local_date(run_start, zone).isoformat()
    results: list[dict[str, Any]] = []

    for member in members:
        handle = member.get("github") or None
        availability = {
            "github": "observed" if handle else "skipped", "linear": linear_state,
        }
        # Fully covered repeats need no write lock. If there is a gap, another
        # writer may fill it before we acquire the lock, so check again under it.
        covered = [] if conn.in_transaction else covered_spans(
            conn, member["id"], zone, lookback_hours, since=window.since,
        )
        if subtract(window, covered):
            covered = covered_spans_for_write(
                conn, member["id"], zone, lookback_hours, since=window.since,
            )
        rows: list[dict[str, Any]] = []
        for piece in uncovered_slices(window, covered, zone):
            span = piece.window
            key = (span.since, span.until)
            if key not in by_slice:
                by_slice[key] = github_metrics.slice_metrics(github_read, span)
            metrics = dict(by_slice[key].get(handle) or github_metrics._blank())
            metrics["pr_cycle_hours"] = list(metrics["pr_cycle_hours"])
            metrics.update(
                linear_window.slice_metrics(linear_read, member["name"], span)
                if linear_read is not None else _NO_LINEAR
            )
            if span.until == run_start:
                metrics.update(github_now.get(handle) or {
                    "open_prs": 0, "prs_opened": 0, "stale_hours": 0.0, "rotting_prs": 0,
                })
                metrics.update(
                    linear_window.readings(linear_read, member["name"], window)
                    if linear_read is not None else {"issues_in_progress": 0}
                )
            metrics["source_availability"] = dict(availability)
            score = score_of(metrics)
            conn.execute(
                """INSERT INTO performance_snapshots
                   (member_id, date, source, metrics, score, window_start, window_end)
                   VALUES (?, ?, 'sync', ?, ?, ?, ?)""",
                (member["id"], piece.day.isoformat(), json.dumps(metrics), score,
                 iso_utc(span.since), iso_utc(span.until)),
            )
            rows.append({
                "date": piece.day.isoformat(), "window_start": iso_utc(span.since),
                "window_end": iso_utc(span.until), "metrics": metrics, "score": score,
            })
        total = (
            merge_metrics([row["metrics"] for row in rows]) if rows
            else blank_metrics(availability)
        )
        results.append({
            "member_id": member["id"], "member_name": member["name"], "date": day,
            "metrics": total, "score": score_of(total),
            "errors": list(notes or []), "rows": rows,
        })
    return results
