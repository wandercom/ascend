"""Framework measurements and provenance when snapshots carry source availability."""

from __future__ import annotations

import pytest

from ascend.integrations.frameworks import (
    compute_dora,
    compute_dx_core4,
    compute_space,
    frameworks_report,
)
from tests.test_frameworks import _assert_cell_valid, full_metrics as full_metrics


def _assert_not_measured(cell: dict) -> None:
    assert cell["status"] == "not_measured"
    assert cell["value"] is None
    _assert_cell_valid(cell)


def test_skipped_github_leaves_deployment_frequency_unmeasured() -> None:
    metrics = {
        "prs_merged": 0,
        "period_days": 7,
        "source_availability": {"github": "skipped", "linear": "observed"},
    }
    _assert_not_measured(compute_dora(metrics)["deployment_frequency"])


def test_unavailable_linear_leaves_change_failure_rate_unmeasured() -> None:
    metrics = {
        "prs_merged": 4,
        "reopened": 0,
        "source_availability": {"github": "observed", "linear": "unavailable"},
    }
    _assert_not_measured(compute_dora(metrics)["change_failure_rate"])


def test_skipped_linear_leaves_impact_unmeasured() -> None:
    metrics = {
        "issues_completed": 0,
        "source_availability": {"github": "observed", "linear": "skipped"},
    }
    _assert_not_measured(compute_dx_core4(metrics)["Impact"])


def test_unavailable_github_leaves_communication_unmeasured() -> None:
    metrics = {
        "reviews_given": 0,
        "coauthored_commits": 0,
        "source_availability": {"github": "unavailable", "linear": "observed"},
    }
    _assert_not_measured(compute_space(metrics)["Communication"])


def test_activity_keeps_observed_github_zeros_without_linear() -> None:
    metrics = {
        "commits_count": 0,
        "prs_opened": 0,
        "issues_completed": 9,
        "source_availability": {"github": "observed", "linear": "unavailable"},
    }
    activity = compute_space(metrics)["Activity"]
    assert activity["status"] == "proxy"
    assert activity["value"] == 0


def test_report_counts_observed_merges_and_excludes_unknown_reopens() -> None:
    metrics = {
        "prs_merged": 0,
        "reopened": 0,
        "source_availability": {"github": "observed", "linear": "unknown"},
    }
    report = frameworks_report(metrics)
    provenance = report["provenance"]
    assert provenance["measured_inputs"] == ["prs_merged"]
    assert "prs_merged" not in provenance["absent_inputs"]
    assert "reopened" in provenance["absent_inputs"]
    assert provenance["input_coverage"] == "1/15"
    _assert_not_measured(report["dx_core4"]["Quality"])


def test_missing_github_entry_keeps_linear_measurements(full_metrics: dict) -> None:
    full_metrics["source_availability"] = {"linear": "observed"}
    report = frameworks_report(full_metrics)
    assert report["provenance"]["measured_inputs"] == [
        "bug_share",
        "issues_completed",
        "issues_in_progress",
        "period_days",
        "reopened",
        "sentiment_score",
    ]
    _assert_not_measured(report["dora"]["lead_time"])
    assert report["space"]["Activity"]["status"] == "proxy"
    assert report["space"]["Activity"]["value"] == full_metrics["issues_completed"]
    assert report["dx_core4"]["Quality"]["value"] == {
        "reopened": full_metrics["reopened"],
        "bug_share": full_metrics["bug_share"],
    }


def test_missing_linear_entry_keeps_github_measurements(full_metrics: dict) -> None:
    full_metrics["source_availability"] = {"github": "observed"}
    report = frameworks_report(full_metrics)
    assert report["provenance"]["absent_inputs"] == [
        "bug_share",
        "issues_completed",
        "issues_in_progress",
        "reopened",
    ]
    _assert_not_measured(report["dora"]["change_failure_rate"])
    _assert_not_measured(report["dx_core4"]["Quality"])
    assert report["dora"]["deployment_frequency"]["value"] == pytest.approx(
        full_metrics["prs_merged"] / full_metrics["period_days"]
    )
    assert report["space"]["Performance"]["value"] == pytest.approx(
        full_metrics["prs_merged"] / full_metrics["commits_count"]
    )


def test_empty_availability_leaves_both_sources_unknown(full_metrics: dict) -> None:
    full_metrics["source_availability"] = {}
    provenance = frameworks_report(full_metrics)["provenance"]
    assert provenance["measured_inputs"] == ["period_days", "sentiment_score"]
    assert provenance["cell_status_counts"] == {
        "measured": 0,
        "proxy": 1,
        "not_measured": 12,
    }


def test_observed_zero_reopens_give_zero_change_failure_rate() -> None:
    metrics = {
        "prs_merged": 4,
        "reopened": 0,
        "source_availability": {"github": "observed", "linear": "observed"},
    }
    rate = compute_dora(metrics)["change_failure_rate"]
    assert rate["status"] == "proxy"
    assert rate["value"] == 0


@pytest.mark.parametrize(
    "coverage",
    [
        {},
        {"source_availability": {"github": "observed", "linear": "observed"}},
    ],
    ids=["plain", "observed"],
)
def test_report_preserves_zero_measurements(coverage: dict) -> None:
    metrics = {
        "commits_count": 0,
        "prs_opened": 0,
        "prs_merged": 0,
        "period_days": 7,
        "issues_completed": 0,
        "reviews_given": 0,
        "coauthored_commits": 0,
    }
    report = frameworks_report({**metrics, **coverage})
    assert report["provenance"]["measured_inputs"] == sorted(metrics)
    frequency = report["dora"]["deployment_frequency"]
    assert frequency["status"] == "proxy"
    assert frequency["value"] == 0
    impact = report["dx_core4"]["Impact"]
    assert impact["status"] == "proxy"
    assert impact["value"] == 0
    activity = report["space"]["Activity"]
    assert activity["status"] == "measured"
    assert activity["value"] == 0
    communication = report["space"]["Communication"]
    assert communication["status"] == "measured"
    assert communication["value"] == 0
