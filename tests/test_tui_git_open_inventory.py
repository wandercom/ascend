"""Open pull requests are daily readings in the terminal Git report."""

from __future__ import annotations

import sys
from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime
from unittest.mock import Mock, patch

import pytest

from ascend import clock
from ascend.db import init_db
from ascend.integrations.window_snapshot import blank_metrics
from ascend.snapshot_days import score_of
from tests.test_reports import _add_snapshot, isolated_home as isolated_home


@pytest.fixture
def workspace(isolated_home, monkeypatch):
    (isolated_home / "config.yaml").write_text("timezone: UTC\n")
    monkeypatch.setattr(clock, "now", lambda: datetime(2026, 8, 5, 18, tzinfo=UTC))
    with closing(init_db(isolated_home / "ascend.db")) as conn, conn:
        conn.executemany(
            "INSERT INTO members (id, name, github) VALUES (?, ?, ?)",
            [
                (1, "Liri", "liricode"),
                (2, "Nemi", "nemicode"),
                (3, "Veli", "velicode"),
                (4, "Sora", "soracode"),
                (5, "Mavi", "mavicode"),
            ],
        )
    return isolated_home


def _snapshot(home, member_id, day, *, github="observed", linear="observed", **counts):
    metrics = blank_metrics({"github": github, "linear": linear})
    metrics.update(counts)
    if "prs_opened" in counts:
        metrics["open_prs"] = counts["prs_opened"]
    _add_snapshot(home, member_id, day, metrics, score_of(metrics))


def _git_row(member):
    # Capture the Markdown sent to the Git widget without starting a terminal.
    with patch.dict(sys.modules, {
        "textual.app": Mock(),
        "textual.binding": Mock(),
        "textual.containers": Mock(Vertical=object),
        "textual.widgets": Mock(),
    }):
        from ascend.tui.screens.reports import ReportsPanel

    widgets = defaultdict(Mock)
    widgets["#report-tabs"].active = "tab-git"
    panel = ReportsPanel()
    with patch.object(panel, "query_one", lambda selector, *_: widgets[selector], create=True):
        panel.refresh_data()

    update = widgets["#report-git"].update
    update.assert_called_once()
    report = update.call_args.args[0]
    header, _, *rows = [
        [cell.strip().casefold() for cell in line.strip("|").split("|")]
        for line in report.splitlines() if line.startswith("|")
    ]
    row, = [row for row in rows if row[header.index("member")] == member.casefold()]
    return dict(zip(header, row, strict=True))


def _open_count(row):
    # Check the value independently of the change from "PRs Opened" to "Peak open PRs".
    value, = [value for label, value in row.items() if "open" in label]
    return value


def test_git_labels_peak_open_prs(workspace):
    _snapshot(workspace, 1, "2026-08-05", prs_opened=1)
    row = _git_row("Liri")
    assert "peak open prs" in row or "peak open pull requests" in row
    assert "prs opened" not in row


def test_git_counts_persistent_open_prs_once(workspace):
    for day in ("2026-08-03", "2026-08-04", "2026-08-05"):
        _snapshot(workspace, 1, day, prs_opened=3)

    assert _open_count(_git_row("Liri")) == "3"


def test_git_shows_daily_peak_and_sums_events(workspace):
    _snapshot(workspace, 2, "2026-08-03", prs_opened=2, commits_count=1, prs_merged=1)
    _snapshot(workspace, 2, "2026-08-04", prs_opened=7, commits_count=2, prs_merged=2)
    _snapshot(workspace, 2, "2026-08-05", prs_opened=4, commits_count=3, prs_merged=1)

    row = _git_row("Nemi")
    assert row["commits"] == "6"
    assert row["prs merged"] == "4"
    assert _open_count(row) == "7"


def test_git_uses_last_reading_of_each_day_before_taking_peak(workspace):
    # The daily merger orders a day's rows by insertion ID. Both slices carry events.
    _snapshot(workspace, 3, "2026-08-04", prs_opened=9, commits_count=2, prs_merged=1)
    _snapshot(workspace, 3, "2026-08-04", prs_opened=2, commits_count=5, prs_merged=2)
    _snapshot(workspace, 3, "2026-08-05", prs_opened=5, commits_count=1, prs_merged=1)

    row = _git_row("Veli")
    assert row["commits"] == "8"
    assert row["prs merged"] == "4"
    assert _open_count(row) == "5"


def test_git_historical_days_without_open_readings_show_unknown(workspace):
    _snapshot(workspace, 4, "2026-08-03", commits_count=2)
    _snapshot(workspace, 4, "2026-08-04", commits_count=3)

    row = _git_row("Sora")
    assert row["commits"] == "5"
    assert _open_count(row) == "unknown"


def test_git_unavailable_github_zeros_show_unknown(workspace):
    for day in ("2026-08-04", "2026-08-05"):
        _snapshot(workspace, 5, day, github="unavailable", prs_opened=0)

    assert _open_count(_git_row("Mavi")) == "unknown"


def test_git_observed_zero_is_a_reading(workspace):
    _snapshot(workspace, 1, "2026-08-05", prs_opened=0, linear="unavailable")

    assert _open_count(_git_row("Liri")) == "0"


def test_git_no_snapshots_show_unknown(workspace):
    _snapshot(workspace, 1, "2026-08-05", prs_opened=3)

    assert _open_count(_git_row("Sora")) == "unknown"


def test_git_legacy_zero_without_coverage_shows_unknown(workspace):
    metrics = {"commits_count": 0, "prs_opened": 0, "prs_merged": 0}
    _add_snapshot(workspace, 5, "2026-08-05", metrics, score_of(metrics))

    assert _open_count(_git_row("Mavi")) == "unknown"


def test_git_skipped_zero_before_a_handle_was_added_shows_unknown(workspace):
    _snapshot(workspace, 5, "2026-08-04", github="skipped", prs_opened=0)

    assert _open_count(_git_row("Mavi")) == "unknown"


def test_git_keeps_an_observed_peak_across_gaps(workspace):
    _snapshot(workspace, 1, "2026-08-03", prs_opened=4)
    _snapshot(workspace, 1, "2026-08-04", commits_count=2)
    _snapshot(workspace, 1, "2026-08-05", github="unavailable", prs_opened=0)

    assert _open_count(_git_row("Liri")) == "4"


def test_git_ignores_a_higher_reading_with_unknown_coverage(workspace):
    # A partial GitHub read can leave counts without confirming coverage.
    _snapshot(workspace, 2, "2026-08-04", prs_opened=8, github="unknown")
    _snapshot(workspace, 2, "2026-08-05", prs_opened=2)

    assert _open_count(_git_row("Nemi")) == "2"


def test_git_checks_coverage_after_merging_the_day(workspace):
    # A day with an unavailable slice isn't observed even if the final slice was.
    _snapshot(workspace, 3, "2026-08-04", github="unavailable", prs_opened=0)
    _snapshot(workspace, 3, "2026-08-04", prs_opened=8)
    _snapshot(workspace, 3, "2026-08-05", prs_opened=3)

    assert _open_count(_git_row("Veli")) == "3"
