"""Uniform decimal readings in cohort statistics, analysis and outlier detection."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from ascend.analysis.normalization import cohort_stats, zscore
from ascend.analysis.outliers import DimensionSpec, detect_outliers
from ascend.integrations.window_snapshot import blank_metrics
from tests.test_analysis_human_review_rate import _store, workspace as workspace
from tests.test_analysis_peer_comparison import _profile
from tests.test_reports import _capture_json, isolated_home as isolated_home


@pytest.mark.parametrize("value, count", [(0.1, 3), (0.4, 6)])
def test_uniform_decimals_have_exact_center_and_no_spread(value: float, count: int) -> None:
    stats = cohort_stats([value] * count)

    assert stats == {"n": count, "mean": value, "median": value, "sd": 0.0}


def test_report_analysis_identical_daily_bug_shares(workspace: Path) -> None:
    names = ("Neri", "Luma", "Sori")
    metrics = blank_metrics({"github": "observed", "linear": "observed"})
    metrics.update(issues_completed=5, issues_touched=5, bug_issues=1, bug_share=0.2)
    for name in names:
        _store(workspace, name, metrics)

    report = _capture_json(["report-analysis", "--days", "1"])
    # The workspace also includes a staff engineer in another cohort.
    peers = [p for p in report["engineers"] if p["member"] in names]
    assert {p["member"] for p in peers} == set(names)
    assert len({p["cohort"] for p in peers}) == 1
    assert [p["metrics"]["bug_share"] for p in peers] == [0.2] * 3
    assert [p["standing"]["bug_share"] for p in peers] == [0.0] * 3


def test_identical_bug_shares_do_not_trigger_high_flags() -> None:
    members = [dict(_profile(i, f"peer{i}"), bug_share=0.7) for i in range(3)]
    spec = DimensionSpec("bug_heavy", "bug_share", "high_bad", threshold_sd=0.5)

    assert detect_outliers(members, [spec]) == []


def test_identical_merge_rates_do_not_trigger_low_flags() -> None:
    members = [dict(_profile(i, f"peer{i}"), merges_per_week=0.4) for i in range(6)]
    spec = DimensionSpec("low_output", "merges_per_week", "low_bad", threshold_sd=0.5)

    assert detect_outliers(members, [spec]) == []


def test_identical_cycle_hours_have_zero_zscores() -> None:
    hours = [2.8] * 3
    stats = cohort_stats(hours)

    assert [zscore(value, stats) for value in hours] == [0.0] * 3


def test_distinct_decimals_keep_their_small_spread() -> None:
    # The nearest floats on either side of 0.75 are equally far from the mean.
    step = math.ulp(0.75)
    low, high = 0.75 - step, 0.75 + step
    stats = cohort_stats([low, high, high, low])

    assert stats["sd"] == step
    assert zscore(low, stats) == -1.0
    assert zscore(high, stats) == 1.0
