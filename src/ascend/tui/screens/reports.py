"""Reports screen — tabbed report views."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime, timedelta

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import ScrollableContainer, Vertical
from textual.widgets import Markdown, Static, TabbedContent, TabPane


class ReportsPanel(Vertical):
    """Report viewer with tabs for different report types."""

    DEFAULT_CSS = """
    #report-tabs, #report-tabs > ContentSwitcher, #tab-performance {
        height: 1fr;
    }
    """

    BINDINGS = [
        Binding("r", "regenerate", "Regenerate", show=False),
    ]

    def compose(self) -> ComposeResult:
        yield Static("[b]Reports[/b]", classes="panel-title")
        with TabbedContent(
            "Dashboard", "Team", "Git", "Progress", "Performance", id="report-tabs",
        ):
            with TabPane("Dashboard", id="tab-dashboard"):
                yield Markdown("*Loading...*", id="report-dashboard")
            with TabPane("Team", id="tab-team"):
                yield Markdown("*Loading...*", id="report-team")
            with TabPane("Git", id="tab-git"):
                yield Markdown("*Loading...*", id="report-git")
            with TabPane("Progress", id="tab-progress"):
                yield Markdown("*Loading...*", id="report-progress")
            with TabPane("Performance", id="tab-performance"):
                with ScrollableContainer():
                    yield Markdown("*Loading...*", id="report-performance")

    def on_mount(self) -> None:
        self.refresh_data()

    def on_tabbed_content_tab_activated(self, event: TabbedContent.TabActivated) -> None:
        if event.pane.id == "tab-performance":
            self.refresh_data(performance_only=True)

    def refresh_data(self, *, performance_only: bool = False) -> None:
        from ascend.config import DB_PATH
        from ascend.db import get_connection

        if not DB_PATH.exists():
            for report in self.query(Markdown):
                report.update("*Run 'ascend init' first*")
            return

        conn = get_connection(DB_PATH)
        try:
            # Today by the one clock, in the zone snapshot rows are dated in.
            from ascend.worktime import days_ago
            to_date = days_ago(0)
            from_date = days_ago(30)

            if not performance_only:
                self._build_dashboard_report(conn, from_date, to_date)
                self._build_team_report(conn, from_date, to_date)
                self._build_git_report(conn, from_date, to_date)
                self._build_progress_report(conn, from_date, to_date)
            if self.query_one("#report-tabs", TabbedContent).active == "tab-performance":
                self._build_performance_report(conn, from_date, to_date)
        finally:
            conn.close()

    def _build_dashboard_report(self, conn, from_date: str, to_date: str) -> None:
        total_members = conn.execute(
            "SELECT COUNT(*) FROM members WHERE status = 'active'"
        ).fetchone()[0]
        total_teams = conn.execute("SELECT COUNT(*) FROM teams").fetchone()[0]
        meeting_count = conn.execute(
            "SELECT COUNT(*) FROM meetings WHERE date >= ? AND date <= ?",
            (from_date, to_date),
        ).fetchone()[0]
        open_items = conn.execute(
            "SELECT COUNT(*) FROM meeting_items WHERE status = 'open'"
        ).fetchone()[0]

        snapshot_rows = conn.execute(
            """SELECT metrics FROM performance_snapshots
               WHERE date >= ? AND date <= ?""",
            (from_date, to_date),
        ).fetchall()

        total_commits = 0
        total_prs = 0
        total_issues = 0
        for row in snapshot_rows:
            m = json.loads(row["metrics"]) if row["metrics"] else {}
            total_commits += m.get("commits_count", 0)
            total_prs += m.get("prs_merged", 0)
            total_issues += m.get("issues_completed", 0)

        parts = [
            f"# Dashboard — {from_date} to {to_date}\n",
            f"- **Active Members:** {total_members}",
            f"- **Teams:** {total_teams}",
            f"- **Total Commits:** {total_commits}",
            f"- **Total PRs Merged:** {total_prs}",
            f"- **Total Issues Completed:** {total_issues}",
            f"- **Meetings:** {meeting_count}",
            f"- **Open Action Items:** {open_items}",
        ]
        self.query_one("#report-dashboard", Markdown).update("\n".join(parts))

    def _build_team_report(self, conn, from_date: str, to_date: str) -> None:
        members = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM members WHERE status = 'active' ORDER BY name"
            ).fetchall()
        ]

        if not members:
            self.query_one("#report-team", Markdown).update("*No active members*")
            return

        parts = [f"# Team Report — {from_date} to {to_date}\n"]
        parts.append("| Member | Commits | PRs Merged | Issues | Avg Activity |")
        parts.append("|--------|---------|------------|--------|-----------|")

        from ascend.commands.report import _measured, _performance_availability
        from ascend.snapshot_days import member_days

        for m in members:
            # One entry per calendar day, however many rows sync stored for it.
            snapshots = member_days(conn, m["id"], from_date, to_date)
            # Team needs Performance's coverage rules but none of its rolling windows.
            coverage = _performance_availability(snapshots)
            complete = {
                source: bool(snapshots) and counts["observed"] == len(snapshots)
                for source, counts in coverage.items()
            }
            commits = prs_merged = issues = avg = None
            if complete["github"]:
                commits = sum(s["metrics"]["commits_count"] for s in snapshots)
                prs_merged = sum(s["metrics"]["prs_merged"] for s in snapshots)
            if complete["linear"]:
                issues = sum(s["metrics"]["issues_completed"] for s in snapshots)
            if all(complete.values()) and all(
                type(s.get("score")) in (int, float) for s in snapshots
            ):
                avg = round(sum(s["score"] for s in snapshots) / len(snapshots), 1)
            parts.append(
                f"| {m['name']} | {_measured(commits)} | {_measured(prs_merged)} "
                f"| {_measured(issues)} | {_measured(avg)} |"
            )

        self.query_one("#report-team", Markdown).update("\n".join(parts))

    def _build_git_report(self, conn, from_date: str, to_date: str) -> None:
        members = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM members WHERE status = 'active' AND github IS NOT NULL ORDER BY name"
            ).fetchall()
        ]

        if not members:
            self.query_one("#report-git", Markdown).update("*No members with GitHub handles*")
            return

        parts = [f"# Git Report — {from_date} to {to_date}\n"]
        parts.append("| Member | GitHub | Commits | Peak Open PRs | PRs Merged |")
        parts.append("|--------|--------|---------|---------------|------------|")

        from ascend.snapshot_days import member_days
        for m in members:
            snapshots = member_days(conn, m["id"], from_date, to_date)

            commits = 0
            prs_merged = 0
            open_counts: list[int] = []
            for s in snapshots:
                met = s["metrics"]
                commits += met.get("commits_count", 0)
                prs_merged += met.get("prs_merged", 0)

                availability = met.get("source_availability")
                reading = met.get("prs_opened")
                if (
                    isinstance(availability, dict)
                    and availability.get("github") == "observed"
                    and type(reading) is int
                    and reading >= 0
                ):
                    open_counts.append(reading)

            peak_open_prs = max(open_counts, default="Unknown")
            parts.append(
                f"| {m['name']} | @{m['github']} | {commits} | {peak_open_prs} | {prs_merged} |"
            )

        self.query_one("#report-git", Markdown).update("\n".join(parts))

    def _build_progress_report(self, conn, from_date: str, to_date: str) -> None:
        daily: dict[str, dict] = defaultdict(lambda: {"total": 0.0, "count": 0})

        from ascend.snapshot_days import all_days
        rows = all_days(conn, from_date, to_date)  # one entry per member per day

        for r in rows:
            d = daily[r["date"]]
            d["total"] += r["score"] or 0
            d["count"] += 1

        if not daily:
            self.query_one("#report-progress", Markdown).update("*No snapshot data*")
            return

        parts = [f"# Progress — {from_date} to {to_date}\n"]
        parts.append(f"**Days with data:** {len(daily)}\n")
        parts.append("| Date | Avg Activity | Snapshots |")
        parts.append("|------|-----------|-----------|")

        for date in sorted(daily.keys()):
            d = daily[date]
            avg = round(d["total"] / d["count"], 1) if d["count"] else 0
            parts.append(f"| {date} | {avg} | {d['count']} |")

        self.query_one("#report-progress", Markdown).update("\n".join(parts))

    def _build_performance_report(self, conn, from_date: str, to_date: str) -> None:
        from ascend.commands.report import _get_flags, _measured, _performance_activity
        from ascend.snapshot_days import member_days
        from ascend.worktime import days_ago

        report = self.query_one("#report-performance", Markdown)
        members = conn.execute(
            "SELECT id, name FROM members WHERE status = 'active' ORDER BY name, id"
        ).fetchall()
        if not members:
            report.update("*No active members*")
            return

        # Both four-week windows must fit, from 56 days ago through yesterday.
        covers_momentum = from_date <= days_ago(56) and to_date >= days_ago(1)
        parts = [f"# Performance Report — {from_date} to {to_date}\n"]
        for member in members:
            snapshots = member_days(conn, member["id"], from_date, to_date)
            activity = _performance_activity(snapshots, _get_flags(conn, member["id"]))
            metrics = activity["metrics"]
            momentum = activity["momentum"] if covers_momentum else None

            # Keep free-form roster names on one line and literal in Markdown.
            name = " ".join(member["name"].splitlines()).strip() or "Member"
            name = re.sub(r"([\\`*_\[\]~#<&])", r"\\\1", name)
            parts.append(f"## {name} (ID: {member['id']})\n")
            parts.append(f"**Status:** {activity['status']}\n")
            parts.append(f"- Snapshot days: {len(snapshots)}")
            parts.append(f"- Commits: {_measured(metrics['commits_count'])}")
            parts.append(f"- Peak open PRs: {_measured(metrics['prs_opened'])}")
            parts.append(f"- PRs merged: {_measured(metrics['prs_merged'])}")
            parts.append(f"- Reviews given: {_measured(metrics['reviews_given'])}")
            parts.append(f"- Co-authored commits: {_measured(metrics['coauthored_commits'])}")
            parts.append(f"- Issues completed: {_measured(metrics['issues_completed'])}")
            parts.append(f"- Issues in progress: {_measured(metrics['issues_in_progress'])}")
            parts.append(f"- Avg activity index: {_measured(activity['avg_score'])}")
            parts.append(f"- Velocity (weekly): {_measured(activity['velocity'])}")
            parts.append(f"- Momentum (4w delta): {_measured(momentum)}")

            parts.append("\n### Source coverage\n")
            for source, label in (("github", "GitHub"), ("linear", "Linear")):
                counts = activity["source_availability"][source]
                summary = ", ".join(f"{state}: {count}" for state, count in counts.items())
                parts.append(f"- {label}: {summary}")
            parts.append("")

        report.update("\n".join(parts))

    def action_regenerate(self) -> None:
        self.refresh_data()
        self.app.notify("Reports regenerated")
