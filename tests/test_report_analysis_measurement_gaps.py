"""Cycle p85 and bug share need measured days and complete sync coverage."""

from contextlib import closing
from datetime import UTC
from pathlib import Path

import pytest

from ascend.commands import coach
from ascend.db import get_connection
from ascend.integrations.github_window import GithubRead
from ascend.integrations.linear_window import LinearRead
from ascend.integrations.window_snapshot import store_window
from ascend.sync_windows import Window
from tests.sync_watermark_support import HOUR, START
from tests.test_analysis_human_review_rate import REPORT, _profiles, _store
from tests.test_report_analysis_peer_scope import (
    _eligible_ids, _observed, workspace as workspace,
)
from tests.test_reports import _capture, _capture_json, isolated_home as isolated_home
from tests.test_sync_watermark_daily import issue

DIMENSIONS = ("pr_cycle_p85_hours", "bug_share")


@pytest.fixture
def peers(workspace: Path) -> Path:
    _store(workspace, "Mira", _observed(1, 0, 0, reopened=0, bugs=1, stale=2, cycle=2))
    _store(workspace, "Pax", _observed(1, 0, 0, reopened=0, bugs=3, stale=4, cycle=6))
    return workspace


def _sync(sol: dict, start: int, end: int) -> None:
    window = Window(since=START.replace(hour=start), until=START.replace(hour=end))
    github = GithubRead(window=window, handles=["sol"])
    linear = LinearRead()
    at = START.replace(hour=9, minute=30)
    if window.contains(at):
        github.merged.append({"at": at, "created": at - 4 * HOUR, "pr": {"author": "sol"}})
        bug = issue(1, at, "In Progress", "bug")
        bug["assignee"] = {"name": "Sol"}
        linear.issues.append(bug)
    with closing(get_connection(coach.DB_PATH)) as conn, conn:
        store_window(
            conn, [sol], window, window.until, UTC, 24, github, linear, linear_state="observed",
        )


@pytest.fixture
def sol_with_gap(peers: Path) -> dict:
    sol = _capture_json(["roster-add", "Sol", "--title", "Senior Engineer", "--github", "sol"])
    _capture(["roster-flag", "Sol", "criticality:standard"])
    sol["github"] = "sol"
    _sync(sol, 9, 10)
    _sync(sol, 11, 13)
    return sol


def _assert_missing(profiles: dict, key: str) -> None:
    sol = profiles["Sol"]
    assert sol["comparison_eligible"] is True
    assert sol["comparisons"][key] == {"cohort_n": 2, "gap": "missing_measurement"}
    assert key not in sol.get("standing", {})
    for name, score in [("Mira", -1.00), ("Pax", 1.00)]:
        assert profiles[name]["comparisons"][key] == {"cohort_n": 2, "gap": None}
        assert profiles[name]["standing"][key] == score


def _assert_measured(profile: dict, key: str, score: float) -> None:
    assert profile["comparisons"][key] == {"cohort_n": 3, "gap": None}
    assert profile["standing"][key] == score


@pytest.mark.parametrize("key, reading", [("pr_cycle_p85_hours", 4), ("bug_share", 1.0)])
def test_sync_gap_preserves_individual_reading_only(
    sol_with_gap: dict, key: str, reading: float,
) -> None:
    profiles = _profiles()
    assert profiles["Sol"]["metrics"][key] == reading
    _assert_missing(profiles, key)


def test_sync_gap_preserves_observed_stale_hours(sol_with_gap: dict) -> None:
    sol = _profiles()["Sol"]
    assert sol["metrics"]["stale_hours"] == 0.0
    _assert_measured(sol, "stale_hours", -1.22)


@pytest.mark.parametrize("key", DIMENSIONS)
def test_filtered_standing_excludes_peer_with_sync_gap(sol_with_gap: dict, key: str) -> None:
    report = _capture_json(REPORT + ["--member", "Mira"])
    mira, = report["engineers"]
    assert mira["member"] == "Mira"
    eligible = _eligible_ids(report)
    assert len(eligible) == 3
    assert sol_with_gap["id"] in eligible
    assert mira["standing"][key] == -1.00
    assert mira["comparisons"][key] == {"cohort_n": 2, "gap": None}


@pytest.mark.parametrize("key, mira, sol", [
    ("pr_cycle_p85_hours", -1.22, 0.00),
    ("bug_share", -1.34, 1.07),
])
def test_quiet_backfill_restores_standings(
    sol_with_gap: dict, key: str, mira: float, sol: float,
) -> None:
    _sync(sol_with_gap, 10, 11)
    member, = _capture_json(REPORT + ["--member", "Mira"])["engineers"]
    _assert_measured(member, key, mira)
    _assert_measured(_profiles()["Sol"], key, sol)


def _zero(**support) -> dict:
    # Sparse snapshots carry the readings directly, without default counters or samples.
    return {
        "source_availability": {"github": "observed", "linear": "observed"},
        "pr_cycle_p85_hours": 0.0, "bug_share": 0.0, **support,
    }


@pytest.mark.parametrize("key", DIMENSIONS)
def test_null_counts_do_not_support_zero_readings(peers: Path, key: str) -> None:
    _store(peers, "Sol", _zero(prs_merged=None, issues_touched=None, issues_completed=0))
    _assert_missing(_profiles(), key)


def test_completed_issues_support_only_zero_bug_share(peers: Path) -> None:
    _store(peers, "Sol", _zero(issues_completed=3))
    profiles = _profiles()
    _assert_measured(profiles["Sol"], "bug_share", -1.07)
    _assert_missing(profiles, "pr_cycle_p85_hours")


def test_zero_cycle_sample_does_not_supply_missing_issue_counts(peers: Path) -> None:
    _store(peers, "Sol", _zero(prs_merged=1, pr_cycle_hours=[0.0]))
    profiles = _profiles()
    _assert_measured(profiles["Sol"], "pr_cycle_p85_hours", -1.07)
    _assert_missing(profiles, "bug_share")


def test_null_completed_count_cannot_support_zero_bug_share(peers: Path) -> None:
    _store(peers, "Sol", _zero(issues_completed=None))
    _assert_missing(_profiles(), "bug_share")


def test_zero_cycle_sample_suffices_without_a_merge_count(peers: Path) -> None:
    _store(peers, "Sol", _zero(pr_cycle_hours=[0.0]))
    _assert_measured(_profiles()["Sol"], "pr_cycle_p85_hours", -1.07)


@pytest.mark.parametrize("key", DIMENSIONS)
def test_legacy_merge_count_and_touched_issues_support_zero_readings(
    peers: Path, key: str,
) -> None:
    _store(peers, "Sol", _zero(prs_merged=1, issues_touched=1))
    _assert_measured(_profiles()["Sol"], key, -1.07)


@pytest.mark.parametrize("samples", [[], None], ids=["empty", "null"])
def test_empty_samples_prevent_fallback_to_merges(
    peers: Path, samples: list[float] | None,
) -> None:
    _store(peers, "Sol", _zero(prs_merged=1, pr_cycle_hours=samples))
    _assert_missing(_profiles(), "pr_cycle_p85_hours")


@pytest.mark.parametrize("touched", [None, 0])
def test_present_touched_count_prevents_fallback_to_completed(
    peers: Path, touched: int | None,
) -> None:
    _store(peers, "Sol", _zero(issues_touched=touched, issues_completed=3))
    _assert_missing(_profiles(), "bug_share")


@pytest.mark.parametrize("key, reading", [("pr_cycle_p85_hours", 4), ("bug_share", 0.5)])
def test_unsupported_zero_day_does_not_dilute_daily_average(
    peers: Path, key: str, reading: float,
) -> None:
    measured = _observed(1, 0, 0, reopened=0, bugs=2, stale=3, cycle=4)
    _store(peers, "Sol", measured, _zero())
    sol = _profiles()["Sol"]
    assert sol["metrics"][key] == reading
    _assert_measured(sol, key, 0.00)
