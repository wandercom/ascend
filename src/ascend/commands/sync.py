"""Sync commands — github, linear, slack, snapshot.

Each source keeps a stored watermark and a run reads from it to the run
start; see ``ascend.commands.sync_sources``. ``--hours`` and ``--since`` set
the start of the window for one run.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import timedelta
from typing import Any, Optional

from ascend import clock
from ascend.audit import log_operation
from ascend.commands import sync_sources as sources
from ascend.config import DB_PATH, load_config
from ascend.db import get_connection
from ascend.output import exit_with_error, render_output
from ascend.sync_windows import SOURCES, Window, read_request
from ascend.worktime import TimeError, day_start, local_date, workspace_zone


def _get_conn() -> sqlite3.Connection:
    return get_connection(DB_PATH)


def _resolve_member(member: str, conn: sqlite3.Connection) -> Optional[dict]:
    """Resolve member by name, github, or ID. Returns dict or None."""
    if member.isdigit():
        row = conn.execute("SELECT id, name, github, email, personal_email FROM members WHERE id = ?", (int(member),)).fetchone()
    else:
        row = conn.execute(
            "SELECT id, name, github, email, personal_email FROM members WHERE LOWER(name) = LOWER(?) OR github = ?",
            (member, member),
        ).fetchone()
    return dict(row) if row else None


def _begin(args: argparse.Namespace) -> sources.SyncRun:
    """Check the window first because opening the database can create or migrate it."""
    config = load_config()
    hours = getattr(args, "hours", None)
    since_text = getattr(args, "since", None)
    conn = None
    try:
        zone = workspace_zone(config)
        read_request(hours, since_text, clock.now(), zone)
        conn = _get_conn()
        return sources.start_run(
            conn, config, hours=hours, since_text=since_text,
            member_filter=getattr(args, "member", None),
            resolve_member=_resolve_member,
        )
    except TimeError as exc:
        if conn is not None:
            conn.close()
        exit_with_error(str(exc))


def cmd_sync(args: argparse.Namespace) -> None:
    """Run all integrations and take snapshots."""
    run = _begin(args)
    windows = {name: run.window(name) for name in SOURCES}
    github = sources.github_read(run, sources.union(windows["github"], windows["snapshots"]))
    linear = sources.linear_read(run, sources.union(windows["linear"], windows["snapshots"]))

    results: dict[str, Any] = {
        "github": sources.github_source(run, github, windows["github"]),
        "linear": sources.linear_source(run, linear, windows["linear"]),
        "slack": sources.slack_source(run, windows["slack"]),
    }
    results["snapshots"], snapshots = sources.snapshots_source(
        run, github, linear, windows["snapshots"]
    )
    results["sources"] = {
        **{name: results[name]["source"] for name in ("github", "linear", "slack")},
        "snapshots": snapshots.as_json(),
    }
    run.conn.close()
    log_operation("sync", args={"member": run.member_filter})

    if getattr(args, "json", False):
        render_output(results, json_mode=True)
    else:
        _print_sync_summary(results)


def cmd_sync_github(args: argparse.Namespace) -> None:
    """Fetch GitHub data."""
    run = _begin(args)
    window = run.window("github")
    result = sources.github_source(run, sources.github_read(run, window), window)
    run.conn.close()
    log_operation("sync github", args={"member": run.member_filter})

    if getattr(args, "json", False):
        render_output(result, json_mode=True)
    else:
        _print_github_summary(result)
        _print_source("github", result["source"])


def cmd_sync_linear(args: argparse.Namespace) -> None:
    """Fetch Linear data."""
    run = _begin(args)
    window = run.window("linear")
    result = sources.linear_source(run, sources.linear_read(run, window), window)
    run.conn.close()
    log_operation("sync linear", args={"member": run.member_filter})

    if getattr(args, "json", False):
        render_output(result, json_mode=True)
    else:
        _print_linear_summary(result)
        _print_source("linear", result["source"])


def cmd_sync_slack(args: argparse.Namespace) -> None:
    """Fetch Slack data."""
    run = _begin(args)
    result = sources.slack_source(run, run.window("slack"))
    run.conn.close()
    log_operation("sync slack")

    if getattr(args, "json", False):
        render_output(result, json_mode=True)
    else:
        _print_slack_summary(result)
        _print_source("slack", result["source"])


def cmd_sync_snapshot(args: argparse.Namespace) -> None:
    """Take performance snapshots."""
    run = _begin(args)
    window = run.window("snapshots")
    result, report = sources.snapshots_source(
        run, sources.github_read(run, window), sources.linear_read(run, window), window
    )
    run.conn.close()
    log_operation("sync snapshot", args={"member": run.member_filter})

    if getattr(args, "json", False):
        render_output(result, json_mode=True)
        return
    for s in result:
        errors = ", ".join(s.get("errors", [])) if s.get("errors") else "none"
        m = s["metrics"]
        render_output(
            f"  {s['member_name']}: score={s['score']:.0f} "
            f"(commits={m.get('commits_count', 0)}, "
            f"prs_opened={m.get('prs_opened', 'n/a')}, "
            f"prs_merged={m.get('prs_merged', 0)}, "
            f"issues={m.get('issues_completed', 0)}) "
            f"rows={len(s.get('rows', []))} errors=[{errors}]"
        )
    stored = sum(len(s.get("rows", [])) for s in result)
    render_output(f"\n{stored} snapshot(s) taken." if stored else "No snapshots taken.")
    _print_source("snapshots", report.as_json())


def cmd_sync_backfill(args: argparse.Namespace) -> None:
    """Backfill snapshots for past days, through the same windowed writer.

    Covers the ``--days`` whole calendar days before today (workspace time
    zone). It only adds the slices not already stored, never rewrites a row,
    never moves a watermark, and carries no point-in-time readings.
    """
    from ascend.integrations import window_snapshot
    from ascend.integrations.linear_window import LinearRead

    run = _begin(args)
    json_mode = getattr(args, "json", False)
    if run.member_missing:
        run.conn.close()
        render_output(f"Member '{run.member_filter}' not found.")
        return
    today = local_date(run.run_start, run.zone)
    window = Window(
        since=day_start(today - timedelta(days=getattr(args, "days", 30)), run.zone),
        until=day_start(today, run.zone),
    )
    skip_linear = getattr(args, "no_linear", False)
    github = sources.github_read(run, window)
    linear = (
        LinearRead(status="not_configured", reason="skipped (--no-linear)")
        if skip_linear else sources.linear_read(run, window)
    )
    problem = (
        f"github: {github.status} — {github.reason}" if github.status != "complete"
        else f"linear: {linear.status} — {linear.reason}" if linear.status == "failed"
        else None
    )
    if problem:
        run.conn.close()
        if json_mode:
            render_output([], json_mode=True)
        sys.stderr.write(f"Backfill stored nothing ({problem}).\n")
        raise SystemExit(1)

    configured = linear.status == "complete"
    results = window_snapshot.store_window(
        run.conn, [run.member] if run.member else run.roster, window, run.run_start,
        run.zone, run.config.default_lookback_hours, github,
        linear if configured else None,
        linear_state="observed" if configured else "skipped" if skip_linear else "unavailable",
    )
    run.conn.commit()
    run.conn.close()
    log_operation("sync backfill", args={"member": run.member_filter, "days": getattr(args, "days", 30)})

    rows = [
        {"member_id": r["member_id"], "member_name": r["member_name"],
         "errors": r["errors"], **row}
        for r in results for row in r["rows"]
    ]
    if json_mode:
        render_output(rows, json_mode=True)
        return
    for date_str in sorted({row["date"] for row in rows}):
        active = sum(1 for row in rows if row["date"] == date_str and row["score"] > 0)
        render_output(f"  {date_str}: {active} active member(s)")
    active_rows = sum(1 for row in rows if row["score"] > 0)
    render_output(f"\nBackfill complete: {len(rows)} snapshots added, {active_rows} with activity.")


# -- Display helpers --

def _print_source(name: str, source: dict) -> None:
    render_output(sources.SourceReport(
        status=source["status"], window=Window(**source["window"]),
        watermark=source["watermark"], watermark_moved=source["watermark_moved"],
        reason=source["reason"],
    ).line(name))


def _print_sync_summary(results):
    render_output("## Sync Results\n")
    render_output("### GitHub")
    _print_github_summary(results.get("github"))
    render_output("\n### Linear")
    _print_linear_summary(results.get("linear"))
    render_output("\n### Slack")
    _print_slack_summary(results.get("slack"))
    render_output("\n### Snapshots")
    stored = sum(len(s.get("rows", [])) for s in results.get("snapshots") or [])
    render_output(f"  {stored} snapshot(s) taken.")
    render_output("\n### Sources")
    for name in SOURCES:
        _print_source(name, results["sources"][name])


def _print_github_summary(result):
    if not result:
        return
    if result.get("error"):
        render_output(f"  Error: {result['error']}")
        return
    for r in result.get("results", []):
        commits = len(r.get("commits", []))
        prs_open = len(r.get("prs", {}).get("open", []))
        prs_merged = len(r.get("prs", {}).get("merged", []))
        render_output(f"  {r['member']}: {commits} commits, {prs_open} open PRs, {prs_merged} merged PRs")


def _print_linear_summary(result):
    if not result:
        return
    if result.get("error"):
        render_output(f"  Error: {result['error']}")
        return
    for r in result.get("results", []):
        render_output(f"  {r['member']}: {r['count']} issues")


def _print_slack_summary(result):
    if not result:
        return
    if result.get("error"):
        render_output(f"  Error: {result['error']}")
        return
    for ch in result.get("channels", []):
        if ch.get("error"):
            render_output(f"  #{ch.get('channel', '?')}: Error — {ch['error']}")
        else:
            render_output(
                f"  #{ch['channel']}: {ch['message_count']} messages, "
                f"{ch['active_threads']} active threads, {len(ch.get('notable', []))} notable"
            )
