"""Individual performance reports in the terminal UI."""

from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager, closing
from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

import pytest
from textual.widgets import ContentSwitcher, Static, Tab, TabbedContent

from ascend import clock, config
from ascend.db import init_db
from ascend.integrations.window_snapshot import blank_metrics
from ascend.snapshot_days import score_of
from ascend.tui.app import AscendApp
from ascend.tui.screens.reports import ReportsPanel

SNAPSHOT_DAYS = r"snapshots?|snapshot days"
AVG_ACTIVITY = r"(?:avg|average) activity(?: index)?"


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ASCEND_HOME", tmp_path)
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.yaml")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "ascend.db")
    config.CONFIG_PATH.write_text("timezone: America/Chicago\n")
    # Still August 5 in the workspace.
    monkeypatch.setattr(clock, "now", lambda: datetime(2026, 8, 6, 2, tzinfo=UTC))
    return config.DB_PATH


@pytest.fixture
def report_db(workspace):
    with closing(init_db(workspace)) as conn:
        conn.executemany(
            "INSERT INTO members (id, name, github, status) VALUES (?, ?, ?, ?)",
            [
                (1, "fern", "ferncode", "active"),
                (2, "moss", "mosscode", "active"),
                (3, "reed", "reedcode", "inactive"),
            ],
        )
        conn.commit()
        yield conn


def _snapshot(conn, member_id, day="2026-08-04", *, hours=(6, 18), linear="observed", **counts):
    metrics = blank_metrics({"github": "observed", "linear": linear})
    metrics.update(prs_opened=0, issues_in_progress=0)
    metrics.update(counts)
    start, end = (f"{day}T{hour:02}:00:00+00:00" for hour in hours)
    conn.execute(
        """INSERT INTO performance_snapshots
           (member_id, date, source, metrics, score, window_start, window_end)
           VALUES (?, ?, 'sync', ?, ?, ?, ?)""",
        (member_id, day, json.dumps(metrics), score_of(metrics), start, end),
    )
    conn.commit()


@asynccontextmanager
async def performance_screen():
    app = AscendApp()
    async with app.run_test(size=(120, 50)) as pilot:
        await pilot.press("4")
        switcher = app.query_one("#content", ContentSwitcher)
        assert switcher.current == "reports"
        tabs = app.query_one("#report-tabs", TabbedContent)
        choices = {tab.label_text: tab for tab in tabs.query(Tab)}
        assert "Performance" in choices
        tab = choices["Performance"]
        assert await pilot.click(tab)
        await pilot.pause()

        def rendered():
            assert switcher.current == "reports"
            pane = tabs.active_pane
            assert pane is not None and tabs.get_tab(pane) is tab
            assert pane.display and pane.visible
            return "\n".join(
                str(block.render())
                for block in pane.query(Static)
                if block.display and block.visible
            ).casefold()

        yield pilot, rendered


def _section(report, member):
    # Stop at the next member so another person's figures can't satisfy the check.
    match = re.search(rf"\b{member}\b(.*?)(?=\b(?:fern|moss)\b|\Z)", report, re.S)
    assert match, report
    return match[1]


def _assert_metric(section, label, expected):
    # A separate co-authored commits count must not stand in for commits.
    pattern = rf"(?<!authored )\b(?:{label})[\s:|=]+(unknown|\d+(?:\.\d+)?)\b"
    match = re.search(pattern, section)
    assert match, f"Missing {label} in {section}"
    value = match[1]
    assert (value if value == "unknown" else float(value)) == expected, section


def _assert_day_coverage(section, github, linear):
    # Sources can share a line, and a summary can list states with a count of zero.
    parts = re.split(r"\b(github|linear)\b", section)
    coverage = dict(zip(parts[1::2], parts[2::2]))
    for source, state in [("github", github), ("linear", linear)]:
        summary = coverage.get(source, "")
        match = re.search(rf"(?:\b(\d+)(?:/\d+)? )?\b{state}\b(?:[ :=]+(\d+))?", summary)
        assert match, f"Missing {source} {state} in {section}"
        count = match[2] or match[1]
        assert count in (None, "1"), summary


@pytest.mark.asyncio
async def test_performance_shows_individual_active_members(report_db):
    _snapshot(report_db, 1, commits_count=1)
    _snapshot(report_db, 2, commits_count=7)
    _snapshot(report_db, 3, commits_count=9)

    async with performance_screen() as (_, rendered):
        report = rendered()
        assert "reed" not in report
        fern = _section(report, "fern")
        moss = _section(report, "moss")
        _assert_metric(fern, "commits", 1)
        _assert_metric(moss, "commits", 7)
        assert "quiet" in fern
        assert "on track" in moss


@pytest.mark.asyncio
async def test_performance_counts_two_slices_as_one_day(report_db):
    _snapshot(report_db, 1, hours=(6, 12), commits_count=2)
    _snapshot(report_db, 1, hours=(12, 18), commits_count=3)

    async with performance_screen() as (_, rendered):
        fern = _section(rendered(), "fern")
        _assert_metric(fern, "commits", 5)
        _assert_metric(fern, SNAPSHOT_DAYS, 1)
        _assert_metric(fern, AVG_ACTIVITY, 5)
        _assert_day_coverage(fern, "observed", "observed")


@pytest.mark.asyncio
async def test_performance_preserves_reviews_when_linear_is_unavailable(report_db):
    _snapshot(report_db, 2, reviews_given=4, linear="unavailable")

    async with performance_screen() as (_, rendered):
        moss = _section(rendered(), "moss")
        _assert_metric(moss, r"reviews(?: given(?: on others' prs \(multiplication\))?)?", 4)
        _assert_metric(moss, "issues completed|completed issues", "unknown")
        _assert_metric(moss, AVG_ACTIVITY, "unknown")
        assert re.search(r"\bstatus[\s:|=]+unknown\b", moss)
        _assert_day_coverage(moss, "observed", "unavailable")


@pytest.mark.asyncio
async def test_performance_distinguishes_zero_from_no_snapshots(report_db):
    _snapshot(report_db, 1, commits_count=0)
    with report_db:
        report_db.execute("UPDATE members SET github = NULL WHERE id = 2")

    async with performance_screen() as (_, rendered):
        report = rendered()
        fern = _section(report, "fern")
        moss = _section(report, "moss")
        _assert_metric(fern, "commits", 0)
        _assert_metric(moss, "commits", "unknown")
        assert "no data" in moss


@pytest.mark.asyncio
async def test_performance_refresh_reads_new_day(report_db):
    _snapshot(report_db, 1, commits_count=2)

    async with performance_screen() as (pilot, rendered):
        merged = "prs merged|merged prs|merged pull requests|pull requests merged"
        _assert_metric(_section(rendered(), "fern"), merged, 0)
        _snapshot(report_db, 1, "2026-08-05", prs_merged=3)
        await pilot.press("r")
        await pilot.pause()
        fern = _section(rendered(), "fern")
        _assert_metric(fern, merged, 3)
        _assert_metric(fern, SNAPSHOT_DAYS, 2)


@pytest.mark.asyncio
async def test_performance_uses_reports_workspace_dates(report_db):
    _snapshot(report_db, 1, "2026-07-05", commits_count=10)
    _snapshot(report_db, 1, "2026-07-06", commits_count=2)
    _snapshot(report_db, 1, "2026-08-05", commits_count=4)
    # A row dated in UTC before changing the workspace zone to Chicago.
    _snapshot(report_db, 1, "2026-08-06", hours=(0, 1), commits_count=20)

    async with performance_screen() as (_, rendered):
        _assert_metric(_section(rendered(), "fern"), "commits", 6)


@pytest.mark.asyncio
async def test_performance_prompts_to_initialize_missing_workspace(workspace):
    async with performance_screen() as (_, rendered):
        assert "ascend init" in rendered()
        assert not workspace.exists()


@pytest.mark.asyncio
async def test_performance_short_range_cannot_measure_four_week_change(report_db):
    # Three commits on each of the last 56 completed days. Only 28 recent
    # days and two prior days fit in Reports, producing a spurious +78.
    for age in range(1, 57):
        day = date(2026, 8, 5) - timedelta(days=age)
        _snapshot(report_db, 1, day.isoformat(), commits_count=3)

    async with performance_screen() as (pilot, rendered):
        fern = _section(rendered(), "fern")
        _assert_metric(fern, SNAPSHOT_DAYS, 30)
        _assert_metric(fern, "commits", 90)
        _assert_metric(fern, AVG_ACTIVITY, 3)
        _assert_metric(fern, r"velocity \(weekly\)", 21)
        _assert_metric(fern, r"momentum \(4w delta\)", "unknown")

        # The same data spans two complete four-week windows through yesterday.
        panel = pilot.app.query_one(ReportsPanel)
        panel._build_performance_report(report_db, "2026-06-10", "2026-08-04")
        await pilot.pause()
        fern = _section(rendered(), "fern")
        _assert_metric(fern, SNAPSHOT_DAYS, 56)
        _assert_metric(fern, r"momentum \(4w delta\)", 0)


@pytest.mark.asyncio
async def test_performance_waits_for_selection_with_large_roster(report_db):
    with report_db:
        report_db.executemany(
            "INSERT INTO members (name) VALUES (?)",
            [(f"sprout {i}",) for i in range(63)],
        )

    app = AscendApp()
    with patch.object(ReportsPanel, "_build_performance_report", autospec=True) as build:
        async with app.run_test(size=(120, 50)) as pilot:
            build.assert_not_called()
            await pilot.press("4", "r")
            tabs = app.query_one("#report-tabs", TabbedContent)
            assert tabs.active == "tab-dashboard"
            pane = tabs.active_pane
            assert pane is not None
            assert any("Active Members: 65" in str(block.render()) for block in pane.query(Static))
            build.assert_not_called()
            assert await pilot.click(tabs.get_tab("tab-performance"))
            await pilot.pause()
            build.assert_called_once()
            assert await pilot.click(tabs.get_tab("tab-team"))
            await pilot.press("r")
            build.assert_called_once()


@pytest.mark.asyncio
async def test_performance_labels_peak_open_prs_separately_from_merges(report_db):
    _snapshot(report_db, 1, hours=(6, 12), prs_opened=8, prs_merged=1)
    _snapshot(report_db, 1, hours=(12, 18), prs_opened=5)
    _snapshot(report_db, 1, "2026-08-05", prs_opened=2, prs_merged=3)
    _snapshot(report_db, 2, prs_opened=0)

    async with performance_screen() as (_, rendered):
        report = rendered()
        fern = _section(report, "fern")
        _assert_metric(fern, "prs merged", 4)
        _assert_metric(fern, "peak open prs", 5)
        _assert_metric(_section(report, "moss"), "peak open prs", 0)
        assert "prs opened" not in report


@pytest.mark.asyncio
async def test_performance_attributes_same_name_members_by_id(report_db):
    with report_db:
        report_db.execute("UPDATE members SET name = 'fern', github = NULL WHERE id = 2")
    _snapshot(report_db, 1, commits_count=2)
    _snapshot(report_db, 2, commits_count=7)

    async with performance_screen() as (_, rendered):
        report = rendered()
        assert "fern (id: 1)" in report
        assert "fern (id: 2)" in report
        first, second = report.split("fern (id: 2)")
        _assert_metric(first, "commits", 2)
        _assert_metric(second, "commits", 7)
