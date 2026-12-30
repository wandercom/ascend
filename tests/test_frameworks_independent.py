"""Framework reports with invalid, conflicting, or incomplete measurements."""

from __future__ import annotations

import math

import pytest

from ascend.integrations.frameworks import frameworks_report


@pytest.fixture
def sentiment_metrics() -> dict:
    return {
        "pr_cycle_p85_hours": math.inf,
        "issues_completed": -math.inf,
        "sentiment_score": 0.7,
    }


def test_infinities_are_absent(sentiment_metrics: dict) -> None:
    provenance = frameworks_report(sentiment_metrics)["provenance"]
    assert provenance["measured_inputs"] == ["sentiment_score"]


def test_sentiment_counts_as_proxy(sentiment_metrics: dict) -> None:
    provenance = frameworks_report(sentiment_metrics)["provenance"]
    assert provenance["cell_status_counts"] == {
        "measured": 0,
        "proxy": 1,
        "not_measured": 12,
    }


@pytest.fixture
def fortnight_metrics() -> dict:
    return {
        "prs_merged": 14,
        "period_days": 14,
        "incident_recovery_hours": 4.5,
    }


def test_explicit_period_wins(fortnight_metrics: dict) -> None:
    dora = frameworks_report(fortnight_metrics, period_days=7)["dora"]
    assert dora["deployment_frequency"]["value"] == 2


def test_recovery_hours_are_measured(fortnight_metrics: dict) -> None:
    recovery = frameworks_report(fortnight_metrics, period_days=7)["dora"]["mttr"]
    assert recovery["status"] == "measured"
    assert recovery["value"] == 4.5
    assert recovery["unit"] == "hours"


@pytest.fixture
def partial_metrics() -> dict:
    return {
        "commits_count": 3,
        "prs_opened": 2,
        "reviews_given": 4,
    }


def test_partial_activity_is_proxy(partial_metrics: dict) -> None:
    activity = frameworks_report(partial_metrics)["space"]["Activity"]
    assert activity["value"] == 5
    assert activity["status"] == "proxy"


def test_reviews_alone_give_effectiveness(partial_metrics: dict) -> None:
    effectiveness = frameworks_report(partial_metrics)["dx_core4"]["Effectiveness"]
    assert effectiveness["value"] == 4
    assert effectiveness["status"] == "proxy"


@pytest.fixture
def zero_denominators() -> dict:
    return {
        "period_days": 0,
        "prs_merged": 0,
        "reopened": 2,
        "pr_cycle_p85_hours": 6,
    }


def test_zero_days_keeps_only_lead_time(zero_denominators: dict) -> None:
    dx = frameworks_report(zero_denominators)["dx_core4"]
    assert dx["Speed"]["value"] == {"lead_time_hours": 6}


def test_zero_merges_keeps_reopened_count(zero_denominators: dict) -> None:
    dx = frameworks_report(zero_denominators)["dx_core4"]
    assert dx["Quality"]["value"] == {"reopened": 2}
