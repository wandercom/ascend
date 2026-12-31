"""Report commands — performance, team, progress, git, dashboard, stale, custom."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Optional

from ascend.audit import log_operation
from ascend.config import DB_PATH, load_config
from ascend.db import get_connection
from ascend.output import format_table, print_status, render_output


def _get_conn() -> sqlite3.Connection:
    return get_connection(DB_PATH)


def _resolve_member(identifier: str, conn: sqlite3.Connection) -> Optional[dict]:
    """Resolve member by name, github, email, or ID."""
    if identifier.isdigit():
        row = conn.execute("SELECT * FROM members WHERE id = ?", (int(identifier),)).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM members WHERE LOWER(name) = LOWER(?) OR github = ? OR email = ?",
            (identifier, identifier, identifier),
        ).fetchone()
    return dict(row) if row else None


def _date_range(args: argparse.Namespace) -> tuple[str, str]:
    """Get date range from args, defaulting to last 30 days.

    An explicit --from/--to is used as given. An implicit range ends today by
    the one clock, in the workspace time zone (the zone rows are dated in).
    """
    days = getattr(args, "days", None) or 30
    to_date = getattr(args, "to_date", None)
    from_date = getattr(args, "from_date", None)
    if to_date:
        try:
            datetime.strptime(to_date, "%Y-%m-%d")
        except ValueError:
            to_date = None
    if from_date:
        try:
            datetime.strptime(from_date, "%Y-%m-%d")
        except ValueError:
            from_date = None
    if not to_date:
        from ascend.worktime import days_ago
        to_date = days_ago(0)
    if not from_date:
        from_dt = datetime.strptime(to_date, "%Y-%m-%d") - timedelta(days=int(days))
        from_date = from_dt.strftime("%Y-%m-%d")
    return from_date, to_date


def _get_snapshots(conn: sqlite3.Connection, member_id: int, from_date: str, to_date: str) -> list[dict]:
    """A member's snapshots in a date range, one entry per calendar day.

    Sync may store several rows for one day; they are merged so a day reads
    the same however many runs stored it (ascend.snapshot_days).
    """
    from ascend.snapshot_days import merge_days
    rows = conn.execute(
        """SELECT id, date, source, metrics, score FROM performance_snapshots
           WHERE member_id = ? AND date >= ? AND date <= ?
           ORDER BY date, id""",
        (member_id, from_date, to_date),
    ).fetchall()
    return [
        {"date": d["date"], "source": d["source"], "metrics": d["metrics"], "score": d["score"]}
        for d in merge_days(dict(r) for r in rows)
    ]


def _get_meetings(conn: sqlite3.Connection, member_id: int, from_date: str, to_date: str) -> list[dict]:
    rows = conn.execute(
        """SELECT id, date, source, summary, sentiment_score FROM meetings
           WHERE member_id = ? AND date >= ? AND date <= ?
           ORDER BY date""",
        (member_id, from_date, to_date),
    ).fetchall()
    return [dict(r) for r in rows]


def _get_open_items(conn: sqlite3.Connection, member_id: int) -> list[dict]:
    rows = conn.execute(
        """SELECT mi.id, mi.kind, mi.content, mi.created_at, m.date as meeting_date
           FROM meeting_items mi
           JOIN meetings m ON m.id = mi.meeting_id
           WHERE m.member_id = ? AND mi.status = 'open'
           ORDER BY mi.created_at""",
        (member_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def _get_flags(conn: sqlite3.Connection, member_id: int) -> list[str]:
    rows = conn.execute(
        "SELECT flag FROM member_flags WHERE member_id = ?", (member_id,)
    ).fetchall()
    return [r["flag"] for r in rows]


def _aggregate_metrics(snapshots: list[dict]) -> dict[str, int]:
    """Aggregate metrics across snapshots.

    Event-based metrics (commits, merged PRs, completed issues) are summed.
    Point-in-time metrics (open PRs, in-progress issues) use max to avoid
    double-counting items that persist across multiple daily snapshots; a
    snapshot that does not carry the reading is skipped, never read as zero.
    """
    # Metrics that represent cumulative events — sum them
    _SUM_KEYS = {"commits_count", "prs_merged", "issues_completed", "reviews_given", "coauthored_commits"}
    # Metrics that represent current state — take max
    _MAX_KEYS = {"prs_opened", "issues_in_progress"}

    totals: dict[str, int] = {
        "commits_count": 0,
        "prs_opened": 0,
        "prs_merged": 0,
        "issues_completed": 0,
        "issues_in_progress": 0,
        "reviews_given": 0,
        "coauthored_commits": 0,
    }
    for s in snapshots:
        m = s.get("metrics", {})
        for k in _SUM_KEYS:
            totals[k] += m.get(k, 0)
        for k in _MAX_KEYS:
            if m.get(k) is not None:
                totals[k] = max(totals[k], m[k])
    return totals


def _compute_velocity(snapshots: list[dict], window_days: int = 28) -> float:
    """Compute weekly velocity from snapshot scores."""
    if not snapshots:
        return 0.0
    from ascend.worktime import days_ago
    cutoff = days_ago(window_days)
    recent = [s for s in snapshots if s["date"] >= cutoff]
    if not recent:
        return 0.0
    total_score = sum(s.get("score", 0) or 0 for s in recent)
    weeks = max(1, window_days / 7)
    return round(total_score / weeks, 1)


def _compute_momentum(snapshots: list[dict]) -> float:
    """4-week vs prior 4-week score change."""
    from ascend.worktime import days_ago
    cutoff_recent = days_ago(28)
    cutoff_prior = days_ago(56)
    recent = [s for s in snapshots if s["date"] >= cutoff_recent]
    prior = [s for s in snapshots if cutoff_prior <= s["date"] < cutoff_recent]
    recent_total = sum(s.get("score", 0) or 0 for s in recent)
    prior_total = sum(s.get("score", 0) or 0 for s in prior)
    return round(recent_total - prior_total, 1)


def _member_status(snapshots: list[dict], flags: list[str]) -> str:
    """Heuristic status for a member."""
    if "pip" in flags:
        return "PIP"
    if "pto" in flags:
        return "PTO"
    if not snapshots:
        return "No Data"
    from ascend.worktime import days_ago
    recent = [s for s in snapshots if s["date"] >= days_ago(7)]
    if not recent:
        return "Quiet"
    avg_score = sum(s.get("score") or 0 for s in recent) / len(recent)
    if avg_score >= 15:
        return "Active"
    elif avg_score >= 5:
        return "On Track"
    else:
        return "Quiet"


def _get_team_members(conn: sqlite3.Connection, team_name: str) -> tuple[Optional[dict], list[dict]]:
    """Resolve team and return (team_dict, members_list)."""
    if team_name.isdigit():
        team_row = conn.execute("SELECT * FROM teams WHERE id = ?", (int(team_name),)).fetchone()
    else:
        team_row = conn.execute(
            "SELECT * FROM teams WHERE LOWER(name) = LOWER(?)", (team_name,)
        ).fetchone()
    if not team_row:
        return None, []
    team = dict(team_row)
    members = [dict(r) for r in conn.execute(
        """SELECT m.* FROM members m
           WHERE m.status = 'active'
             AND (m.team_id = ?
                  OR m.id IN (SELECT member_id FROM team_members WHERE team_id = ?))""",
        (team["id"], team["id"]),
    ).fetchall()]
    return team, members


# The performance report requires full source coverage. The dashboard also
# uses these keys to distinguish missing activity from a measured zero.
_PERFORMANCE_SOURCE_KEYS = {
    "github": ("commits_count", "prs_opened", "prs_merged", "reviews_given", "coauthored_commits"),
    "linear": ("issues_completed", "issues_in_progress"),
}
_AVAILABILITY_STATES = ("observed", "unavailable", "skipped", "unknown")


def _performance_availability(snapshots: list[dict]) -> dict[str, dict[str, int]]:
    coverage = {
        source: dict.fromkeys(_AVAILABILITY_STATES, 0)
        for source in _PERFORMANCE_SOURCE_KEYS
    }
    for snapshot in snapshots:
        metrics = snapshot.get("metrics", {})
        marker = metrics.get("source_availability")
        for source, keys in _PERFORMANCE_SOURCE_KEYS.items():
            state = marker.get(source) if isinstance(marker, dict) else None
            if state not in _AVAILABILITY_STATES:
                state = "unknown"
            # A point-in-time reading may be absent (only the slice that ends
            # at a run carries it); when present it must be a count like the rest.
            if state == "observed" and not all(
                (metrics.get(key) is None and key in ("prs_opened", "issues_in_progress"))
                or (type(metrics.get(key)) is int and metrics[key] >= 0)
                for key in keys
            ):
                state = "unknown"
            coverage[source][state] += 1
    return coverage


def _performance_activity(snapshots: list[dict], flags: list[str]) -> dict[str, Any]:
    coverage = _performance_availability(snapshots)
    complete = {
        source: bool(snapshots) and counts["observed"] == len(snapshots)
        for source, counts in coverage.items()
    }
    metrics: dict[str, int | None] = {}
    for source, keys in _PERFORMANCE_SOURCE_KEYS.items():
        if complete[source]:
            # Preserve the existing sums for event counters and maxima for
            # point-in-time counters, without reading an unavailable source.
            # A reading is taken only from the days that carry it.
            for key in keys:
                if key in ("prs_opened", "issues_in_progress"):
                    values = [
                        snapshot["metrics"][key] for snapshot in snapshots
                        if snapshot["metrics"].get(key) is not None
                    ]
                    metrics[key] = max(values) if values else None
                else:
                    metrics[key] = sum(snapshot["metrics"][key] for snapshot in snapshots)
        else:
            metrics.update(dict.fromkeys(keys))
    scored = all(complete.values()) and all(
        type(snapshot.get("score")) in (int, float) for snapshot in snapshots
    )
    if scored:
        avg_score = round(sum(s["score"] for s in snapshots) / len(snapshots), 1)
        velocity = _compute_velocity(snapshots)
        momentum = _compute_momentum(snapshots)
        status = _member_status(snapshots, flags)
    else:
        avg_score = velocity = momentum = None
        status = _member_status([], flags)
        if snapshots and status == "No Data":
            status = "Unknown"
    return {
        "source_availability": coverage,
        "metrics": metrics,
        "velocity": velocity,
        "momentum": momentum,
        "avg_score": avg_score,
        "status": status,
    }


def _measured(value: Any) -> Any:
    return "Unknown" if value is None else value


# ---- Report: Performance (individual member) ----

def cmd_report_performance(args: argparse.Namespace) -> None:
    """Individual performance report."""
    conn = _get_conn()
    json_mode = getattr(args, "json", False)
    copy = getattr(args, "copy", False)
    member_filter = getattr(args, "member", None)
    team_filter = getattr(args, "team", None)
    from_date, to_date = _date_range(args)

    if member_filter:
        m = _resolve_member(member_filter, conn)
        if not m:
            conn.close()
            render_output({"error": f"member '{member_filter}' not found"}, json_mode=True)
            return
        members = [m]
    elif team_filter:
        team, members = _get_team_members(conn, team_filter)
        if not team:
            conn.close()
            render_output({"error": f"team '{team_filter}' not found"}, json_mode=True)
            return
    else:
        members = [dict(r) for r in conn.execute(
            "SELECT * FROM members WHERE status = 'active'"
        ).fetchall()]

    results = []
    for m in members:
        snapshots = _get_snapshots(conn, m["id"], from_date, to_date)
        meetings = _get_meetings(conn, m["id"], from_date, to_date)
        open_items = _get_open_items(conn, m["id"])
        flags = _get_flags(conn, m["id"])
        activity = _performance_activity(snapshots, flags)
        avg_sentiment = (
            round(sum(mt.get("sentiment_score") or 0 for mt in meetings) / len(meetings), 2)
            if meetings else None
        )

        results.append({
            "member": m["name"],
            "member_id": m["id"],
            "github": m.get("github"),
            "title": m.get("title"),
            "flags": flags,
            "period": {"from": from_date, "to": to_date},
            "snapshots_count": len(snapshots),
            **activity,
            "meetings_count": len(meetings),
            "avg_sentiment": avg_sentiment,
            "open_items_count": len(open_items),
            "open_items": [{"kind": i["kind"], "content": i["content"]} for i in open_items],
        })

    conn.close()
    log_operation("report performance", args={"member": member_filter, "from": from_date, "to": to_date})

    if json_mode:
        data = results if len(results) != 1 else results[0]
        render_output(data, json_mode=True, copy=copy)
    else:
        parts = [f"# Performance Report — {from_date} to {to_date}\n"]
        for r in results:
            parts.append(f"## {r['member']}")
            if r["title"]:
                parts.append(f"*{r['title']}*")
            parts.append(f"**Status:** {r['status']}")
            if r["flags"]:
                parts.append(f"**Flags:** {', '.join(r['flags'])}")
            parts.append("")
            parts.append("### Activity")
            for source, counts in r["source_availability"].items():
                summary = ", ".join(f"{state}: {count}" for state, count in counts.items())
                parts.append(f"- {source} snapshot availability: {summary}")
            parts.append(f"- Commits: {_measured(r['metrics']['commits_count'])}")
            parts.append(f"- PRs opened: {_measured(r['metrics']['prs_opened'])}")
            parts.append(f"- PRs merged: {_measured(r['metrics']['prs_merged'])}")
            parts.append(f"- Issues completed: {_measured(r['metrics']['issues_completed'])}")
            parts.append(f"- Issues in progress: {_measured(r['metrics']['issues_in_progress'])}")
            parts.append(f"- Reviews given on others' PRs (multiplication): {_measured(r['metrics'].get('reviews_given'))}")
            parts.append(f"- Co-authored commits on others' work (multiplication): {_measured(r['metrics'].get('coauthored_commits'))}")
            parts.append("")
            parts.append("### Visible Activity")
            parts.append("_Activity index = weighted sum of commits/PRs/issues. An indicator of visible output, not a performance verdict; prevention, multiplication, and craft do not register here._")
            parts.append(f"- Avg activity index: {_measured(r['avg_score'])}")
            parts.append(f"- Velocity (weekly): {_measured(r['velocity'])}")
            parts.append(f"- Momentum (4w delta): {_measured(r['momentum'])}")
            parts.append(f"- Snapshots: {r['snapshots_count']}")
            parts.append("")
            parts.append("### Meetings")
            parts.append(f"- Count: {r['meetings_count']}")
            if r["avg_sentiment"] is not None:
                parts.append(f"- Avg sentiment: {r['avg_sentiment']}")
            parts.append(f"- Open action items: {r['open_items_count']}")
            if r["open_items"]:
                for item in r["open_items"][:5]:
                    parts.append(f"  - [{item['kind']}] {item['content']}")
            parts.append("")
            parts.append("---")
        parts.append(f"\nGenerated: {datetime.now().strftime('%Y-%m-%d %H:%M')}")
        render_output("\n".join(parts), copy=copy)


# ---- Report: Team ----

def cmd_report_team(args: argparse.Namespace) -> None:
    """Team health report."""
    conn = _get_conn()
    json_mode = getattr(args, "json", False)
    copy = getattr(args, "copy", False)
    team_name = getattr(args, "team", None)
    from_date, to_date = _date_range(args)

    if team_name:
        team, members = _get_team_members(conn, team_name)
        if not team:
            conn.close()
            render_output({"error": f"team '{team_name}' not found"}, json_mode=True)
            return
        team_label = team["name"]
    else:
        team = None
        members = [dict(r) for r in conn.execute(
            "SELECT * FROM members WHERE status = 'active'"
        ).fetchall()]
        team_label = "All Members"

    member_reports = []
    total_commits = 0
    total_prs_merged = 0
    total_issues = 0
    total_score = 0.0

    for m in members:
        snapshots = _get_snapshots(conn, m["id"], from_date, to_date)
        flags = _get_flags(conn, m["id"])
        totals = _aggregate_metrics(snapshots)
        velocity = _compute_velocity(snapshots)
        status = _member_status(snapshots, flags)
        avg_score = (
            round(sum(s["score"] or 0 for s in snapshots) / len(snapshots), 1)
            if snapshots else 0
        )
        member_reports.append({
            "member": m["name"],
            "status": status,
            "commits": totals["commits_count"],
            "prs_merged": totals["prs_merged"],
            "issues_completed": totals["issues_completed"],
            "velocity": velocity,
            "avg_score": avg_score,
            "snapshots": len(snapshots),
        })
        total_commits += totals["commits_count"]
        total_prs_merged += totals["prs_merged"]
        total_issues += totals["issues_completed"]
        total_score += avg_score

    team_avg_score = round(total_score / len(members), 1) if members else 0

    result = {
        "team": team_label,
        "period": {"from": from_date, "to": to_date},
        "member_count": len(members),
        "total_commits": total_commits,
        "total_prs_merged": total_prs_merged,
        "total_issues_completed": total_issues,
        "avg_score": team_avg_score,
        "members": member_reports,
    }

    conn.close()
    log_operation("report team", args={"team": team_name, "from": from_date, "to": to_date})

    if json_mode:
        render_output(result, json_mode=True, copy=copy)
    else:
        parts = [f"# Team Report — {team_label} — {from_date} to {to_date}\n"]
        parts.append(f"**Members:** {result['member_count']}")
        parts.append(f"**Total commits:** {result['total_commits']}")
        parts.append(f"**Total PRs merged:** {result['total_prs_merged']}")
        parts.append(f"**Total issues completed:** {result['total_issues_completed']}")
        parts.append(f"**Avg activity index:** {result['avg_score']}")
        parts.append("")
        headers = ["Member", "Status", "Commits", "PRs Merged", "Issues", "Velocity", "Avg Activity"]
        rows = [
            [r["member"], r["status"], str(r["commits"]), str(r["prs_merged"]),
             str(r["issues_completed"]), str(r["velocity"]), str(r["avg_score"])]
            for r in member_reports
        ]
        parts.append(format_table(headers, rows))
        parts.append(f"\nGenerated: {datetime.now().strftime('%Y-%m-%d %H:%M')}")
        render_output("\n".join(parts), copy=copy)


# ---- Report: Progress ----

def cmd_report_progress(args: argparse.Namespace) -> None:
    """Project progress report (snapshot trends)."""
    conn = _get_conn()
    json_mode = getattr(args, "json", False)
    copy = getattr(args, "copy", False)
    member_filter = getattr(args, "member", None)
    from_date, to_date = _date_range(args)

    if member_filter:
        m = _resolve_member(member_filter, conn)
        if not m:
            conn.close()
            render_output({"error": f"member '{member_filter}' not found"}, json_mode=True)
            return
        members = [m]
    else:
        members = [dict(r) for r in conn.execute(
            "SELECT * FROM members WHERE status = 'active'"
        ).fetchall()]

    daily_data: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"total_score": 0.0, "count": 0, "members": {}}
    )
    for m in members:
        snapshots = _get_snapshots(conn, m["id"], from_date, to_date)
        for s in snapshots:
            d = daily_data[s["date"]]
            d["total_score"] += s.get("score", 0) or 0
            d["count"] += 1
            d["members"][m["name"]] = s.get("score", 0) or 0

    trend = []
    for date in sorted(daily_data.keys()):
        d = daily_data[date]
        avg = round(d["total_score"] / d["count"], 1) if d["count"] else 0
        trend.append({
            "date": date,
            "avg_score": avg,
            "total_score": round(d["total_score"], 1),
            "snapshots": d["count"],
            "members": d["members"],
        })

    result = {
        "period": {"from": from_date, "to": to_date},
        "member_filter": member_filter,
        "days_with_data": len(trend),
        "trend": trend,
    }

    conn.close()
    log_operation("report progress", args={"member": member_filter, "from": from_date, "to": to_date})

    if json_mode:
        render_output(result, json_mode=True, copy=copy)
    else:
        parts = [f"# Progress Report — {from_date} to {to_date}\n"]
        if member_filter:
            parts.append(f"**Member:** {member_filter}")
        parts.append(f"**Days with data:** {result['days_with_data']}")
        parts.append("")
        if trend:
            headers = ["Date", "Avg Activity", "Total Activity", "Snapshots"]
            rows = [
                [t["date"], str(t["avg_score"]), str(t["total_score"]), str(t["snapshots"])]
                for t in trend
            ]
            parts.append(format_table(headers, rows))
        else:
            parts.append("No snapshot data found for this period.")
        parts.append(f"\nGenerated: {datetime.now().strftime('%Y-%m-%d %H:%M')}")
        render_output("\n".join(parts), copy=copy)


# ---- Report: Git ----

def cmd_report_git(args: argparse.Namespace) -> None:
    """Git analytics report."""
    conn = _get_conn()
    json_mode = getattr(args, "json", False)
    copy = getattr(args, "copy", False)
    member_filter = getattr(args, "member", None)
    from_date, to_date = _date_range(args)

    if member_filter:
        m = _resolve_member(member_filter, conn)
        if not m:
            conn.close()
            render_output({"error": f"member '{member_filter}' not found"}, json_mode=True)
            return
        members = [m]
    else:
        members = [dict(r) for r in conn.execute(
            "SELECT * FROM members WHERE status = 'active' AND github IS NOT NULL"
        ).fetchall()]

    results = []
    for m in members:
        snapshots = _get_snapshots(conn, m["id"], from_date, to_date)
        totals = _aggregate_metrics(snapshots)
        velocity = _compute_velocity(snapshots)
        momentum = _compute_momentum(snapshots)
        results.append({
            "member": m["name"],
            "github": m.get("github"),
            "commits": totals["commits_count"],
            "prs_opened": totals["prs_opened"],
            "prs_merged": totals["prs_merged"],
            "velocity": velocity,
            "momentum": momentum,
            "snapshots": len(snapshots),
        })

    conn.close()
    log_operation("report git", args={"member": member_filter, "from": from_date, "to": to_date})

    if json_mode:
        render_output(results, json_mode=True, copy=copy)
    else:
        parts = [f"# Git Report — {from_date} to {to_date}\n"]
        if member_filter:
            parts.append(f"**Member:** {member_filter}")
        parts.append("")
        if results:
            headers = ["Member", "GitHub", "Commits", "PRs Opened", "PRs Merged", "Velocity", "Momentum"]
            rows = [
                [r["member"], r.get("github") or "", str(r["commits"]),
                 str(r["prs_opened"]), str(r["prs_merged"]),
                 str(r["velocity"]), str(r["momentum"])]
                for r in results
            ]
            parts.append(format_table(headers, rows))
        else:
            parts.append("No members with GitHub handles found.")
        parts.append(f"\nGenerated: {datetime.now().strftime('%Y-%m-%d %H:%M')}")
        render_output("\n".join(parts), copy=copy)


# ---- Report: Dashboard ----

def _dashboard_name(name: str) -> str:
    """Keep the name and ID together in roster bullets and ranking rows."""
    return " ".join(name.splitlines()).strip() or "Member"


def _dashboard_days(rows: list[sqlite3.Row]) -> list[dict]:
    """Keep split days unscored when they lack both scores and activity readings."""
    from ascend.integrations.snapshot import _WEIGHTS
    from ascend.snapshot_days import _parsed, merge_days

    def snapshot(row: sqlite3.Row) -> dict:
        metrics = _parsed(row["metrics"])
        marker = metrics.get("source_availability")
        # A missing counter must neither erase another slice nor count as zero.
        # Skipped or unavailable sources can leave zero placeholders.
        for source, keys in _PERFORMANCE_SOURCE_KEYS.items():
            state = marker.get(source) if isinstance(marker, dict) else None
            unavailable = row["score"] is None and state in ("unavailable", "skipped")
            for key in keys:
                value = metrics.get(key)
                if type(value) not in (int, float) or (unavailable and value == 0):
                    metrics.pop(key, None)
        return {**row, "metrics": metrics}

    # merge_days recomputes split days, producing zero even with no readings.
    # A stored zero on any slice is real, including one with no counters.
    stored_scores = {
        (r["member_id"], r["date"]) for r in rows
        if isinstance(r["score"], (int, float))
    }
    days = merge_days(snapshot(row) for row in rows)
    for day in days:
        if (
            (day["member_id"], day["date"]) not in stored_scores
            and _WEIGHTS.keys().isdisjoint(day["metrics"])
        ):
            day["score"] = None
    return days


def cmd_report_dashboard(args: argparse.Namespace) -> None:
    """Org-wide dashboard."""
    from ascend.analysis.eligibility import exclusion_reason

    json_mode = getattr(args, "json", False)
    copy = getattr(args, "copy", False)
    from_date, to_date = _date_range(args)

    with closing(_get_conn()) as conn:
        # Read the roster and activity from the same snapshot, even during a sync.
        if not conn.in_transaction:
            conn.execute("BEGIN")
        members = conn.execute(
            "SELECT id, name, status, title FROM members ORDER BY name, id"
        ).fetchall()
        total_teams = conn.execute("SELECT COUNT(*) FROM teams").fetchone()[0]
        snapshot_rows = conn.execute(
            """SELECT ps.id, ps.member_id, ps.date, ps.metrics, ps.score
               FROM performance_snapshots ps
               JOIN members m ON m.id = ps.member_id
               WHERE ps.date >= ? AND ps.date <= ?
               ORDER BY ps.date, ps.id""",
            (from_date, to_date),
        ).fetchall()
        meeting_count = conn.execute(
            "SELECT COUNT(*) FROM meetings WHERE date >= ? AND date <= ?",
            (from_date, to_date),
        ).fetchone()[0]
        open_items_count = conn.execute(
            "SELECT COUNT(*) FROM meeting_items WHERE status = 'open'"
        ).fetchone()[0]

    # Preserve the dashboard's active headcount independently of role exclusions.
    total_members = sum(m["status"] == "active" for m in members)
    eligible: dict[int, str] = {}
    excluded_members = []
    for m in members:
        reason = exclusion_reason(m["status"], m["title"])
        if reason is None:
            eligible[m["id"]] = m["name"]
        else:
            excluded_members.append({"member_id": m["id"], "member": m["name"], "reason": reason})

    snapshot_counts: dict[int, int] = defaultdict(int)
    member_scores: dict[int, list[float]] = defaultdict(list)
    total_commits = 0
    total_prs = 0
    total_issues = 0
    for row in _dashboard_days(snapshot_rows):
        metrics = row["metrics"]
        total_commits += metrics.get("commits_count", 0)
        total_prs += metrics.get("prs_merged", 0)
        total_issues += metrics.get("issues_completed", 0)
        member_id = row["member_id"]
        if member_id not in eligible:
            continue

        snapshot_counts[member_id] += 1
        # Keep first-snapshot order for ties, even if the first day is unscored.
        scores = member_scores[member_id]
        if isinstance(row["score"], (int, float)):
            scores.append(row["score"])

    averages = {
        member_id: sum(scores) / len(scores)
        for member_id, scores in member_scores.items() if scores
    }

    eligible_members = [
        {
            "member_id": member_id,
            "member": name,
            "has_data": member_id in snapshot_counts,
            "has_score": member_id in averages,
        }
        for member_id, name in eligible.items()
    ]
    member_summaries: list[dict[str, Any]] = [
        {
            "member_id": member_id,
            "member": eligible[member_id],
            "avg_score": round(avg, 1),
            "snapshots": snapshot_counts[member_id],
            "scored_days": len(member_scores[member_id]),
        }
        for member_id, avg in sorted(averages.items(), key=lambda item: -item[1])
    ]

    result = {
        "period": {"from": from_date, "to": to_date},
        "active_members": total_members,
        "teams": total_teams,
        "total_commits": total_commits,
        "total_prs_merged": total_prs,
        "total_issues_completed": total_issues,
        "meetings": meeting_count,
        "open_action_items": open_items_count,
        "eligible_members": eligible_members,
        "excluded_members": excluded_members,
        "member_rankings": member_summaries,
    }

    log_operation("report dashboard", args={"from": from_date, "to": to_date})

    if json_mode:
        render_output(result, json_mode=True, copy=copy)
    else:
        parts = [f"# Dashboard — {from_date} to {to_date}\n"]
        parts.append(f"**Active Members:** {result['active_members']}")
        parts.append(f"**Teams:** {result['teams']}")
        parts.append(f"**Total Commits:** {result['total_commits']}")
        parts.append(f"**Total PRs Merged:** {result['total_prs_merged']}")
        parts.append(f"**Total Issues Completed:** {result['total_issues_completed']}")
        parts.append(f"**Meetings:** {result['meetings']}")
        parts.append(f"**Open Action Items:** {result['open_action_items']}")
        parts.append("\n## Eligible Members")
        for m in eligible_members:
            note = ""
            if not m["has_data"]:
                note = " — No Data"
            elif not m["has_score"]:
                note = " — No Activity Score"
            name = _dashboard_name(m["member"])
            parts.append(f"- {name} (ID {m['member_id']}){note}")
        if not eligible_members:
            parts.append("None")
        parts.append("\n## Excluded Members")
        for m in excluded_members:
            name = _dashboard_name(m["member"])
            parts.append(f"- {name} (ID {m['member_id']}) — {m['reason']}")
        if not excluded_members:
            parts.append("None")
        if member_summaries:
            parts.append("\n## Member Rankings")
            headers = ["ID", "Member", "Avg Activity", "Scored Days", "Snapshots"]
            rows = [
                [
                    str(m["member_id"]), _dashboard_name(m["member"]).replace("|", r"\|"),
                    str(m["avg_score"]), str(m["scored_days"]), str(m["snapshots"]),
                ]
                for m in member_summaries
            ]
            parts.append(format_table(headers, rows))
        parts.append(f"\nGenerated: {datetime.now().strftime('%Y-%m-%d %H:%M')}")
        render_output("\n".join(parts), copy=copy)


# ---- Report: Stale Priority Tickets ----

def cmd_report_stale(args: argparse.Namespace) -> None:
    """Report high-priority/urgent tickets with no recent activity."""
    config = load_config()
    conn = _get_conn()
    json_mode = getattr(args, "json", False)
    copy = getattr(args, "copy", False)
    save = getattr(args, "save", False)

    api_key = os.environ.get(config.linear_api_key_env, "")
    if not api_key:
        conn.close()
        render_output(
            {"error": f"{config.linear_api_key_env} not set"}, json_mode=True
        )
        return

    from ascend.integrations.linear import (
        fetch_stale_priority_issues,
        get_effective_team_ids,
    )

    team_ids = get_effective_team_ids(config)
    if not team_ids:
        conn.close()
        render_output({"error": "no linear team IDs configured"}, json_mode=True)
        return

    # Weekend-aware threshold: 72h on Monday, 48h otherwise
    now = datetime.now()
    stale_hours = 72 if now.weekday() == 0 else 48
    include_all = getattr(args, "all", False)
    stale = fetch_stale_priority_issues(
        api_key, team_ids, stale_hours,
        max_backlog_age=None if include_all else timedelta(days=14),
    )

    # Map Linear assignee names to roster members
    rows = conn.execute(
        "SELECT id, name, slack FROM members WHERE status = 'active'"
    ).fetchall()
    roster_names = {r["name"].lower(): r["name"] for r in rows}
    # Also index by first name and slack name for fuzzy matching
    for r in rows:
        parts = r["name"].split()
        if parts:
            roster_names[parts[0].lower()] = r["name"]
        if r["slack"]:
            roster_names[r["slack"].lower()] = r["name"]

    for item in stale:
        assignee = item.get("assignee_name")
        item["roster_member"] = None
        if assignee:
            key = assignee.lower()
            if key in roster_names:
                item["roster_member"] = roster_names[key]
            else:
                # Fuzzy: check if any roster name contains the assignee or vice versa
                for rk, rv in roster_names.items():
                    if rk in key or key in rk:
                        item["roster_member"] = rv
                        break

    conn.close()
    log_operation(
        "report stale",
        args={"stale_hours": stale_hours, "count": len(stale)},
    )

    if save and not stale.coverage_complete:
        print_status("Linear fetch incomplete. Stale report not saved.")
        save = False

    if json_mode:
        render_output(stale, json_mode=True, copy=copy)

    if not json_mode or save:
        now_str = now.strftime("%Y-%m-%d %H:%M")
        day_name = now.strftime("%A")
        parts = [
            f"# Stale High-Priority Tickets — {now_str}",
            f"**Threshold:** {stale_hours}h ({day_name})",
            f"**Count:** {len(stale)}",
            "",
        ]
        if not stale:
            parts.append("No stale high-priority tickets found.")
        else:
            headers = [
                "Ticket", "Priority", "State", "Stale (h)",
                "Owner", "Title",
            ]
            rows_data = []
            for s in stale:
                owner = s["roster_member"] or s["assignee_name"] or "—"
                rows_data.append([
                    s["identifier"],
                    s["priority_name"],
                    s["state"],
                    str(s["hours_stale"]),
                    owner,
                    s["title"][:60] + ("..." if len(s["title"]) > 60 else ""),
                ])
            parts.append(format_table(headers, rows_data))
            parts.append("")
            # Detail section
            parts.append("## Details\n")
            for s in stale:
                owner = s["roster_member"] or s["assignee_name"] or "Unassigned"
                labels = ", ".join(s["labels"]) if s["labels"] else "none"
                parts.append(
                    f"### {s['identifier']} — {s['title']}\n"
                    f"- **Priority:** {s['priority_name']}\n"
                    f"- **State:** {s['state']}\n"
                    f"- **Owner:** {owner}\n"
                    f"- **Labels:** {labels}\n"
                    f"- **Last activity:** {s['updated_at'][:10]} "
                    f"({s['hours_stale']}h ago)\n"
                    f"- **URL:** {s['url']}\n"
                )
        parts.append(f"\nGenerated: {now_str}")
        output_text = "\n".join(parts)
        if not json_mode:
            render_output(output_text, copy=copy)

        if save:
            reports_dir = Path(config.reports_dir)
            month_dir = reports_dir / now.strftime("%Y-%m")
            project_dir = month_dir / "project"
            project_dir.mkdir(parents=True, exist_ok=True)
            filename = now.strftime("%Y-%m-%d") + "_stale_tickets.md"
            out_path = project_dir / filename
            # Resolve directory links before tempfile normalizes any ".." components.
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=project_dir.resolve(),
                delete_on_close=False,
            ) as tmp:
                tmp.write(output_text + "\n")
                tmp.close()
                os.replace(tmp.name, out_path)
            if not json_mode:
                render_output(f"\nSaved to {out_path}")


# ---- Report: Custom ----

def cmd_report_custom(args: argparse.Namespace) -> None:
    """Free-form AI report from available data."""
    conn = _get_conn()
    json_mode = getattr(args, "json", False)
    copy = getattr(args, "copy", False)
    prompt = args.prompt
    member_filter = getattr(args, "member", None)
    config = load_config()
    from_date, to_date = _date_range(args)

    context_parts = [f"Period: {from_date} to {to_date}\n"]

    if member_filter:
        m = _resolve_member(member_filter, conn)
        if not m:
            conn.close()
            render_output({"error": f"member '{member_filter}' not found"}, json_mode=True)
            return
        members = [m]
        context_parts.append(f"Focus member: {m['name']}")
    else:
        members = [dict(r) for r in conn.execute(
            "SELECT * FROM members WHERE status = 'active'"
        ).fetchall()]

    for m in members:
        snapshots = _get_snapshots(conn, m["id"], from_date, to_date)
        meetings = _get_meetings(conn, m["id"], from_date, to_date)
        open_items = _get_open_items(conn, m["id"])
        flags = _get_flags(conn, m["id"])
        totals = _aggregate_metrics(snapshots)
        context_parts.append(f"\n## {m['name']}")
        if m.get("title"):
            context_parts.append(f"Title: {m['title']}")
        if flags:
            context_parts.append(f"Flags: {', '.join(flags)}")
        context_parts.append(
            f"Commits: {totals['commits_count']}, PRs opened: {totals['prs_opened']}, "
            f"PRs merged: {totals['prs_merged']}, Issues completed: {totals['issues_completed']}"
        )
        if snapshots:
            avg_score = round(sum(s["score"] for s in snapshots) / len(snapshots), 1)
            context_parts.append(f"Avg activity index: {avg_score} ({len(snapshots)} snapshots) — visible-output indicator, not a performance verdict")
        context_parts.append(f"Meetings: {len(meetings)}")
        if meetings:
            for mtg in meetings[-3:]:
                if mtg.get("summary"):
                    context_parts.append(f"  Meeting {mtg['date']}: {mtg['summary'][:200]}")
        if open_items:
            context_parts.append(f"Open items ({len(open_items)}):")
            for item in open_items[:5]:
                context_parts.append(f"  - [{item['kind']}] {item['content']}")

    conn.close()
    context = "\n".join(context_parts)

    from ascend.summarizer import get_client
    client = get_client(config)
    if not client:
        if json_mode:
            render_output({"error": "LLM API key not configured", "context": context}, json_mode=True, copy=copy)
        else:
            render_output(f"Error: LLM API key not configured.\n\nContext data:\n{context}", copy=copy)
        log_operation("report custom", args={"prompt": prompt}, error="no API key")
        return

    system_prompt = (
        "You are an AI assistant for engineering managers. Generate a clear, actionable report "
        "based on the team data provided. Use markdown formatting. Be concise and data-driven. "
        "Highlight risks, wins, and recommended actions."
    )

    try:
        response = client.messages.create(
            model=config.model,
            max_tokens=4096,
            system=system_prompt,
            messages=[{
                "role": "user",
                "content": f"User request: {prompt}\n\nTeam data:\n{context}",
            }],
        )
        report_text = response.content[0].text
    except Exception as e:
        if json_mode:
            render_output({"error": str(e), "context": context}, json_mode=True, copy=copy)
        else:
            render_output(f"LLM error: {e}\n\nContext data:\n{context}", copy=copy)
        log_operation("report custom", args={"prompt": prompt}, error=str(e))
        return

    log_operation("report custom", args={"prompt": prompt}, result="success")

    if json_mode:
        render_output({"prompt": prompt, "report": report_text}, json_mode=True, copy=copy)
    else:
        render_output(report_text, copy=copy)
