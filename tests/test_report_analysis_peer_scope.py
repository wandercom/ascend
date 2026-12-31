"""Peer comparisons in the offline analysis report (ANALYSIS_STANDARD.md §5)."""

from contextlib import closing
from datetime import UTC
from pathlib import Path
from unittest.mock import Mock

import pytest

from ascend import clock
from ascend.commands import coach
from ascend.config import AscendConfig
from ascend.db import get_connection, init_db
from ascend.integrations import github
from ascend.integrations.github_window import GithubRead
from ascend.integrations.window_snapshot import store_window
from ascend.snapshot_days import score_of
from ascend.sync_windows import Window
from tests.sync_watermark_support import HOUR, START
from tests.test_analysis_human_review_rate import REPORT, _messages, _metrics, _store
from tests.test_dashboard_eligibility import _json_rows
from tests.test_reports import (
    _add_snapshot, _capture, _capture_json, isolated_home as isolated_home,
)


@pytest.fixture
def workspace(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # Start without the approval tests' extra Staff Engineer.
    config = AscendConfig(timezone="UTC", repos_dir=str(isolated_home / "repos"))
    monkeypatch.setattr(coach, "DB_PATH", isolated_home / "ascend.db")
    monkeypatch.setattr(coach, "load_config", lambda: config)
    monkeypatch.setattr(clock, "now", lambda: START)
    monkeypatch.setattr(github, "first_commit_date", lambda *a, **kw: "2025-12-05")
    monkeypatch.setattr(github, "tenure_weeks", lambda first: 52.0)
    init_db(coach.DB_PATH).close()
    return isolated_home


def _observed(merged, without, reviews, *, reopened, bugs, stale, cycle):
    metrics = _metrics(merged, without, reviews)
    metrics.update(
        reopened=reopened, issues_touched=4, bug_issues=bugs, bug_share=bugs / 4,
        open_prs=1, stale_hours=stale, pr_cycle_hours=[cycle] * merged,
        pr_cycle_p85_hours=cycle,
    )
    return metrics


@pytest.fixture
def seniors(workspace: Path) -> dict[str, int]:
    # Neri has a distinct z-score in each dimension, including a measured 0% approval rate.
    _store(workspace, "Neri", _observed(2, 2, 6, reopened=3, bugs=2, stale=2, cycle=4))
    _store(workspace, "Sori", _observed(2, 1, 2, reopened=1, bugs=1, stale=4, cycle=2))
    _store(workspace, "Mavi", _observed(6, 0, 4, reopened=1, bugs=2, stale=4, cycle=1))
    return {m["name"]: m["id"] for m in _capture_json(["roster-list"])}


@pytest.fixture
def seniors_with_manager(workspace: Path, seniors: dict) -> dict[str, int]:
    _store(workspace, "Vela", _metrics(4, 1, 90), title="Senior Engineering Manager")
    return seniors


@pytest.fixture
def fourth_senior(seniors: dict) -> dict:
    member = _capture_json([
        "roster-add", "Vela", "--title", "Senior Engineer", "--github", "vela",
    ])
    _capture(["roster-flag", "Vela", "criticality:standard"])
    return {**member, "github": "vela"}


def _eligible_ids(report):
    return {
        row["member_id"] if isinstance(row, dict) else row
        for label, row in _json_rows(report)
        if label.split()[-1] in ("eligible_member_ids", "eligible_members")
    }


def _assert_exclusion(report, name, reason):
    rows = [
        row for _, row in _json_rows(report)
        if isinstance(row, dict) and row.get("member") == name
    ]
    assert reason in _messages(rows), rows


def _review_details(value, path=()):
    """Find review details whether grouped by dimension or by comparison field."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _review_details(item, (*path, key))
    elif isinstance(value, list):
        for item in value:
            yield from _review_details(item, path)
    elif "reviews_given" in path:
        yield path, value


def test_member_filter_keeps_all_measured_reviewers(seniors: dict) -> None:
    report = _capture_json(REPORT + ["--member", "Neri"])
    profile, = report["engineers"]
    assert profile["member"] == "Neri"
    assert profile["metrics"]["reviews_given"] == 6
    assert profile["standing"]["reviews_given"] == 1.22
    assert {n for path, n in _review_details(report) if "cohort_n" in path} == {3}
    assert _eligible_ids(report) == set(seniors.values())


@pytest.mark.parametrize("state, expected, count", [
    ("skipped", 1.00, 2),
    ("observed", 1.34, 3),
])
def test_filtered_reviews_distinguish_skipped_github_from_zero(
    workspace: Path, state: str, expected: float, count: int,
) -> None:
    _store(workspace, "Sori", _metrics(2, 1, 2))
    _store(workspace, "Neri", _metrics(2, 1, 6))
    _store(workspace, "Mavi", _metrics(0, 0, 0, state=state))

    report = _capture_json(REPORT + ["--member", "Neri"])
    profile, = report["engineers"]
    assert profile["standing"]["reviews_given"] == expected
    assert profile["comparisons"]["reviews_given"]["cohort_n"] == count
    assert len(_eligible_ids(report)) == 3

    peer, = _capture_json(REPORT + ["--member", "Mavi"])["engineers"]
    assert peer["comparisons"]["reopened"]["cohort_n"] == 3
    if state == "skipped":
        assert peer["comparisons"]["reviews_given"]["gap"] == "missing_measurement"
        assert "reviews_given" not in peer.get("standing", {})
    else:
        assert peer["standing"]["reviews_given"] == -1.07


def test_missing_daily_readings_do_not_count_as_measured_zeros(workspace: Path) -> None:
    _store(workspace, "Sori", _metrics(2, 1, 2))
    _store(workspace, "Neri", _metrics(2, 1, 6))
    _store(workspace, "Mavi", _metrics(0, 0, 0, state="skipped"))
    _store(workspace, "Vela", _metrics(0, 0, 0))
    profiles = _capture_json(REPORT)["engineers"]
    assert len(profiles) == 4
    for peer in profiles:
        for key in ("stale_hours", "pr_cycle_p85_hours", "bug_share"):
            assert peer["comparisons"][key] == {"cohort_n": 0, "gap": "missing_measurement"}
            assert key not in peer["standing"]


@pytest.mark.parametrize("reading, count", [(None, 3), (0.0, 4)])
def test_split_day_preserves_null_and_zero_readings(
    workspace: Path, fourth_senior: dict, reading: float | None, count: int,
) -> None:
    # Snapshots without daily ingredients carry the readings directly.
    metrics = {
        "source_availability": {"github": "observed", "linear": "observed"},
        "prs_merged": 1, "issues_completed": 1, "reviews_given": 2,
        "pr_cycle_p85_hours": reading, "bug_share": reading,
    }
    day = START.date().isoformat()
    for _ in range(2):
        _add_snapshot(workspace, fourth_senior["id"], day, metrics, score_of(metrics))
    profile, = _capture_json(REPORT + ["--member", "Vela"])["engineers"]
    assert profile["metrics"]["reviews_given"] == 4
    for key in ("bug_share", "pr_cycle_p85_hours"):
        assert profile["comparisons"][key]["cohort_n"] == count
        expected_gap = "missing_measurement" if reading is None else None
        assert profile["comparisons"][key]["gap"] == expected_gap
        assert (key in profile["standing"]) == (reading is not None)


@pytest.mark.parametrize("source, state", [
    ("github", "unknown"),
    ("linear", "unavailable"),
])
def test_partial_coverage_preserves_comparisons_from_the_other_source(
    workspace: Path, seniors: dict, source: str, state: str,
) -> None:
    partial = _metrics(0, 0)
    partial["source_availability"][source] = state
    measured = _observed(2, 2, 4, reopened=0, bugs=0, stale=0, cycle=0)
    _store(workspace, "Vela", partial, measured)

    profile, = _capture_json(REPORT + ["--member", "Vela"])["engineers"]
    assert profile["metrics"]["reviews_given"] == 4
    assert profile["has_data"] is True
    assert set(profile["comparisons"]) == {
        "merges_per_week", "reviews_given", "human_review_rate", "reopened",
        "bug_share", "stale_hours", "pr_cycle_p85_hours",
    }
    for key, comparison in profile["comparisons"].items():
        provider = "linear" if key in ("reopened", "bug_share") else "github"
        if provider == source:
            assert comparison == {"cohort_n": 3, "gap": "missing_measurement"}
            assert key not in profile["standing"]
        else:
            assert comparison == {"cohort_n": 4, "gap": None}
            assert key in profile["standing"]


@pytest.mark.parametrize("null_counter", [False, True])
def test_split_day_cannot_hide_a_missing_review_counter(
    workspace: Path, seniors: dict, null_counter: bool,
) -> None:
    partial = _metrics(0, 0)
    if null_counter:
        partial["reviews_given"] = None
    else:
        del partial["reviews_given"]
    _add_snapshot(workspace, seniors["Sori"], START.date().isoformat(), partial, score_of(partial))
    profile, = _capture_json(REPORT + ["--member", "Sori"])["engineers"]
    assert profile["metrics"]["reviews_given"] == 2
    assert profile["comparisons"]["reviews_given"] == {
        "cohort_n": 2, "gap": "missing_measurement",
    }
    assert profile["comparisons"]["merges_per_week"] == {"cohort_n": 3, "gap": None}


def test_sync_gap_withholds_review_standing_until_backfill(fourth_senior: dict) -> None:
    read = GithubRead(
        window=Window(since=START - 4 * HOUR, until=START), handles=["vela"],
        reviews=[{"reviewer": "vela", "at": START - HOUR, "repo": "amber"}],
    )
    first = Window(since=read.window.since, until=START - 3 * HOUR)
    last = Window(since=START - 2 * HOUR, until=START)
    backfill = Window(since=first.until, until=last.since)
    for windows, count, gap in [
        ([first, last], 3, "missing_measurement"),
        ([backfill], 4, None),
    ]:
        with closing(get_connection(coach.DB_PATH)) as conn, conn:
            for window in windows:
                store_window(conn, [fourth_senior], window, window.until, UTC, 24, read, None)
        profile, = _capture_json(REPORT + ["--member", "Vela"])["engineers"]
        assert profile["metrics"]["reviews_given"] == 1
        assert profile["comparisons"]["reviews_given"] == {"cohort_n": count, "gap": gap}
        assert ("reviews_given" in profile.get("standing", {})) == (gap is None)


@pytest.mark.parametrize("legacy", [False, True])
def test_daily_averages_include_observed_zeros_but_omit_absent_readings(
    workspace: Path, legacy: bool,
) -> None:
    busy = _observed(2, 1, 4, reopened=1, bugs=2, stale=8, cycle=6)
    zero = _observed(2, 1, 0, reopened=0, bugs=0, stale=0, cycle=0)
    idle = _metrics(0, 0)
    if legacy:
        # Older snapshots report completed issues and merges without the ingredients.
        for metrics in (zero, idle):
            metrics["issues_completed"] = metrics.pop("issues_touched")
            del metrics["bug_issues"], metrics["pr_cycle_hours"]
    _store(workspace, "Neri", busy, zero)
    _store(workspace, "Sori", busy, idle)
    profiles = {p["member"]: p for p in _capture_json(REPORT)["engineers"]}
    for key, expected in [("stale_hours", 4), ("bug_share", 0.25), ("pr_cycle_p85_hours", 3)]:
        assert profiles["Neri"]["metrics"][key] == expected
        assert profiles["Sori"]["metrics"][key] == busy[key]
        assert profiles["Neri"]["standing"][key] == -1


def test_member_id_distinguishes_reviewers_with_the_same_name(seniors: dict) -> None:
    _capture(["roster-edit", "Mavi", "--name", "Sori"])
    profile, = _capture_json(REPORT + ["--member", str(seniors["Sori"])])["engineers"]
    assert profile["member"] == "Sori"
    assert profile["metrics"]["reviews_given"] == 2
    assert profile["standing"]["reviews_given"] == -1.22


def test_team_filter_keeps_reviewers_on_other_teams(seniors: dict) -> None:
    with closing(get_connection(coach.DB_PATH)) as conn, conn:
        conn.execute("INSERT INTO teams (id, name) VALUES (41, 'Amber'), (42, 'Blue')")
    for name, team in [("Sori", "41"), ("Mavi", "41"), ("Neri", "42")]:
        _capture(["roster-edit", name, "--team", team])
    report = _capture_json(REPORT + ["--team", "41"])
    assert sorted(
        (p["member"], p["standing"]["reviews_given"]) for p in report["engineers"]
    ) == [("Mavi", 0), ("Sori", -1.22)]
    assert _eligible_ids(report) == set(seniors.values())


def test_manager_is_excluded_from_senior_standings(seniors_with_manager: dict) -> None:
    report = _capture_json(REPORT)
    profiles = {p["member"]: p for p in report["engineers"]}
    names = ("Sori", "Mavi", "Neri")
    assert [profiles[name]["standing"]["reviews_given"] for name in names] == [-1.22, 0, 1.22]
    assert profiles["Neri"]["standing"]["human_review_rate"] == -1.22
    _assert_exclusion(report, "Vela", "engineering_manager")
    assert _eligible_ids(report) == set(seniors_with_manager.values())
    if "Vela" in profiles:
        assert profiles["Vela"].get("standing", {}).get("reviews_given") is None


def test_member_filter_keeps_zero_approval_rate_in_cohort(seniors: dict) -> None:
    args = REPORT + ["--member", "Neri"]
    profile, = _capture_json(args)["engineers"]
    assert profile["member"] == "Neri"
    assert profile["metrics"]["human_review_rate"] == 0
    assert profile["standing"]["human_review_rate"] == -1.22
    row = next(line for line in _capture(args).splitlines() if line.startswith("| Neri "))
    assert [cell.strip() for cell in row.split("|")][-3:-1] == ["-1.22", "0%"]


@pytest.mark.parametrize("dimension, expected", [
    ("merges_per_week", -0.71),
    ("reopened", 1.41),
    ("bug_share", 0.71),
    ("stale_hours", -1.41),
    ("pr_cycle_p85_hours", 1.34),
])
def test_other_dimensions_use_all_eligible_peers(
    seniors_with_manager: dict, dimension: str, expected: float,
) -> None:
    member_id = seniors_with_manager["Neri"]
    profile, = _capture_json(REPORT + ["--member", str(member_id)])["engineers"]
    assert profile["standing"][dimension] == expected


def test_missing_title_preserves_individual_metrics(workspace: Path) -> None:
    member = _capture_json(["roster-add", "Rilo", "--github", "rilo"])
    metrics = _metrics(4, 1, 5)
    _add_snapshot(workspace, member["id"], START.date().isoformat(), metrics, score_of(metrics))
    report = _capture_json(REPORT)
    profile, = report["engineers"]
    assert profile["member"] == "Rilo"
    assert profile["metrics"]["reviews_given"] == 5
    assert profile["metrics"]["human_review_rate"] == 0.75
    assert all(score is None for score in profile.get("standing", {}).values())
    _assert_exclusion(report, "Rilo", "missing_title_or_role")


def test_single_staff_engineer_has_no_comparable_reviewers(workspace: Path) -> None:
    _store(workspace, "Tavi", _metrics(2, 1, 7), title="Staff Engineer")
    report = _capture_json(REPORT)
    profile, = report["engineers"]
    assert profile["member"] == "Tavi"
    assert profile["metrics"]["reviews_given"] == 7
    assert profile.get("standing", {}).get("reviews_given") is None
    assert "no_comparable_peers" in [value for _, value in _review_details(report)]


@pytest.mark.parametrize("status", ["pip", "needs_attention"])
def test_current_status_stays_in_the_cohort(seniors: dict, status: str) -> None:
    _capture(["roster-edit", "Sori", "--status", status])
    report = _capture_json(REPORT + ["--member", "Neri"])
    profile, = report["engineers"]
    assert profile["standing"]["reviews_given"] == 1.22
    assert _eligible_ids(report) == set(seniors.values())


def test_departed_member_explained_even_when_filtered(workspace: Path, seniors: dict) -> None:
    _store(workspace, "Vela", _metrics(4, 1, 90))
    _capture(["roster-edit", "Vela", "--status", "departed"])
    report = _capture_json(REPORT + ["--member", "Neri"])
    profile, = report["engineers"]
    assert profile["standing"]["reviews_given"] == 1.22
    _assert_exclusion(report, "Vela", "departed")
    assert _eligible_ids(report) == set(seniors.values())


@pytest.mark.parametrize("status", ["departed", "  ReSiGnEd "])
def test_departed_exclusion_needs_no_snapshot_or_git_reads(
    workspace: Path, seniors: dict, monkeypatch: pytest.MonkeyPatch, status: str,
) -> None:
    _store(workspace, "Vela", _metrics(4, 1, 90))
    _capture(["roster-edit", "Vela", "--status", status])
    aggregate = Mock(wraps=coach._aggregate_member_metrics)
    first_commit = Mock(wraps=github.first_commit_date)
    monkeypatch.setattr(coach, "_aggregate_member_metrics", aggregate)
    monkeypatch.setattr(github, "first_commit_date", first_commit)

    report = _capture_json(REPORT + ["--member", "Neri"])
    _assert_exclusion(report, "Vela", "departed")
    assert {call.args[1] for call in aggregate.call_args_list} == set(seniors.values())
    assert {call.args[0] for call in first_commit.call_args_list} == {"neri", "sori", "mavi"}


def test_eligible_member_without_snapshots_is_unmeasured(seniors: dict) -> None:
    member = _capture_json([
        "roster-add", "Vela", "--title", "Senior Engineer", "--github", "vela",
    ])
    _capture(["roster-flag", "Vela", "criticality:standard"])
    report = _capture_json(REPORT + ["--member", "Vela"])
    profile, = report["engineers"]
    assert profile["member"] == "Vela"
    assert profile["has_data"] is False
    assert profile.get("standing", {}).get("reviews_given") is None
    assert "missing_measurement" in [value for _, value in _review_details(report)]
    assert {n for path, n in _review_details(report) if "cohort_n" in path} == {3}
    assert _eligible_ids(report) == {*seniors.values(), member["id"]}
