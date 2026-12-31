"""Source coverage in the terminal Team report."""

from __future__ import annotations

import sys
from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from ascend import clock
from ascend.db import init_db
from ascend.integrations.window_snapshot import blank_metrics
from ascend.snapshot_days import score_of
from tests.test_reports import _add_snapshot, isolated_home as isolated_home
from tests.test_tui_git_open_inventory import _snapshot


@pytest.fixture
def workspace(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (isolated_home / "config.yaml").write_text("timezone: UTC\n")
    monkeypatch.setattr(clock, "now", lambda: datetime(2026, 8, 5, 18, tzinfo=UTC))
    with closing(init_db(isolated_home / "ascend.db")) as conn, conn:
        conn.executemany(
            "INSERT INTO members (id, name, github) VALUES (?, ?, ?)",
            [
                (1, "Ari", "aricode"),
                (2, "Bex", "bexcode"),
                (3, "Ciri", None),
                (4, "Daro", "darocode"),
                (5, "Eli", "elicode"),
                (6, "Fara", "faracode"),
            ],
        )
    return isolated_home


def _team_rows() -> dict[str, dict[str, str]]:
    # Capture the Markdown sent to the Team widget without starting a terminal.
    with patch.dict(sys.modules, {
        "textual.app": Mock(),
        "textual.binding": Mock(),
        "textual.containers": Mock(Vertical=object),
        "textual.widgets": Mock(),
    }):
        from ascend.tui.screens.reports import ReportsPanel

    widgets = defaultdict(Mock)
    widgets["#report-tabs"].active = "tab-team"
    panel = ReportsPanel()
    with patch.object(panel, "query_one", lambda selector, *_: widgets[selector], create=True):
        panel.refresh_data()

    update = widgets["#report-team"].update
    update.assert_called_once()
    report = update.call_args.args[0]
    header, _, *rows = [
        [cell.strip() for cell in line.strip("|").split("|")]
        for line in report.splitlines() if line.startswith("|")
    ]
    return {
        row[header.index("Member")]: dict(zip(header, row, strict=True))
        for row in rows
    }


@pytest.mark.parametrize("with_peer", [False, True])
def test_team_no_snapshots_show_unknown(workspace: Path, with_peer: bool) -> None:
    if with_peer:
        _snapshot(workspace, 2, "2026-08-05", commits_count=6)

    row = _team_rows()["Ari"]
    assert row["Commits"] == "Unknown"
    assert row["PRs Merged"] == "Unknown"
    assert row["Issues"] == "Unknown"
    assert row["Avg Activity"] == "Unknown"


def test_team_unavailable_linear_preserves_github(workspace: Path) -> None:
    _snapshot(workspace, 2, "2026-08-05", commits_count=6, prs_merged=2, linear="unavailable")

    row = _team_rows()["Bex"]
    assert row["Commits"] == "6"
    assert row["PRs Merged"] == "2"
    assert row["Issues"] == "Unknown"
    assert row["Avg Activity"] == "Unknown"


def test_team_skipped_github_preserves_linear(workspace: Path) -> None:
    _snapshot(workspace, 3, "2026-08-05", github="skipped", issues_completed=3)

    row = _team_rows()["Ciri"]
    assert row["Commits"] == "Unknown"
    assert row["PRs Merged"] == "Unknown"
    assert row["Issues"] == "3"
    assert row["Avg Activity"] == "Unknown"


def test_team_one_unknown_github_day_withholds_period_totals(workspace: Path) -> None:
    _snapshot(workspace, 4, "2026-08-04", commits_count=4, prs_merged=1, issues_completed=1)
    _snapshot(workspace, 4, "2026-08-05", github="unknown", commits_count=9, issues_completed=2)

    row = _team_rows()["Daro"]
    assert row["Commits"] == "Unknown"
    assert row["PRs Merged"] == "Unknown"
    assert row["Issues"] == "3"
    assert row["Avg Activity"] == "Unknown"


def test_team_distinguishes_observed_zeros_from_unmarked_zeros(workspace: Path) -> None:
    _snapshot(workspace, 5, "2026-08-05")
    metrics = blank_metrics({})
    del metrics["source_availability"]
    _add_snapshot(workspace, 6, "2026-08-05", metrics, score_of(metrics))

    rows = _team_rows()
    eli = rows["Eli"]
    assert eli["Commits"] == "0"
    assert eli["PRs Merged"] == "0"
    assert eli["Issues"] == "0"
    assert float(eli["Avg Activity"]) == 0
    fara = rows["Fara"]
    assert fara["Commits"] == "Unknown"
    assert fara["PRs Merged"] == "Unknown"
    assert fara["Issues"] == "Unknown"
    assert fara["Avg Activity"] == "Unknown"


def test_team_missing_daily_score_only_withholds_average(workspace: Path) -> None:
    _snapshot(workspace, 2, "2026-08-04", commits_count=2, prs_merged=1)
    metrics = blank_metrics({"github": "observed", "linear": "observed"})
    metrics.update(commits_count=3, issues_completed=1)
    _add_snapshot(workspace, 2, "2026-08-05", metrics, None)

    row = _team_rows()["Bex"]
    assert row["Commits"] == "5"
    assert row["PRs Merged"] == "1"
    assert row["Issues"] == "1"
    assert row["Avg Activity"] == "Unknown"


def test_team_unavailable_linear_slice_keeps_day_incomplete(workspace: Path) -> None:
    _snapshot(workspace, 2, "2026-08-05", commits_count=2, linear="unavailable")
    _snapshot(workspace, 2, "2026-08-05", commits_count=4, prs_merged=1, issues_completed=3)

    row = _team_rows()["Bex"]
    assert row["Commits"] == "6"
    assert row["PRs Merged"] == "1"
    assert row["Issues"] == "Unknown"
    assert row["Avg Activity"] == "Unknown"


def test_team_later_linear_read_cannot_fill_an_earlier_gap(workspace: Path) -> None:
    # A failed Linear read can leave issues counted from an earlier team.
    _snapshot(workspace, 2, "2026-08-04", linear="unavailable", issues_completed=2, prs_merged=1)
    _snapshot(workspace, 2, "2026-08-05", issues_completed=3, prs_merged=2)

    row = _team_rows()["Bex"]
    assert row["Commits"] == "0"
    assert row["PRs Merged"] == "3"
    assert row["Issues"] == "Unknown"
    assert row["Avg Activity"] == "Unknown"


def test_team_averages_observed_days_including_zero(workspace: Path) -> None:
    _snapshot(workspace, 5, "2026-08-04", commits_count=2)
    _snapshot(workspace, 5, "2026-08-04", commits_count=3)
    _snapshot(workspace, 5, "2026-08-05")

    row = _team_rows()["Eli"]
    assert row["Commits"] == "5"
    assert float(row["Avg Activity"]) == 2.5
