"""Boundary cases for cohort comparisons and outlier explanations."""

from __future__ import annotations

import pytest

from ascend.analysis.outliers import DimensionSpec, detect_outliers


def test_two_measured_members_per_level():
    members = [
        {"name": "a", "level": "I", "reopened": 0},
        {"name": "b", "level": "I", "reopened": 2},
        {"name": "missing", "level": "I"},
        {"name": "c", "level": "II", "reopened": 100},
        {"name": "d", "level": "II", "reopened": 102},
    ]
    spec = DimensionSpec("repeated_failures", "reopened", threshold_sd=0.5)

    flags = detect_outliers(members, [spec])

    # Within each pair the higher value is exactly one SD above its own mean.
    assert sorted((f["member"], f["cohort_n"], f["z_score"]) for f in flags) == [
        ("b", 2, 1.0),
        ("d", 2, 1.0),
    ]


@pytest.mark.parametrize(
    "direction,values",
    [
        ("high_bad", [0, 0, 0, 0, 5]),
        ("low_bad", [5, 5, 5, 5, 0]),
    ],
)
def test_exact_threshold_is_not_flagged(direction, values):
    # Population SD is 2 and the last value is exactly 4 from the mean.
    members = [{"name": f"m{i}", "metric": v} for i, v in enumerate(values)]
    spec = DimensionSpec("metric", "metric", direction=direction, threshold_sd=2.0)

    assert detect_outliers(members, [spec]) == []


def test_all_qualifying_members_are_flagged():
    # Both spikes have z = sqrt(5), above the two-SD threshold.
    values = [0] * 10 + [6, 6]
    members = [{"name": f"m{i}", "reopened": v} for i, v in enumerate(values)]
    spec = DimensionSpec("repeated_failures", "reopened")

    flags = detect_outliers(members, [spec])

    assert sorted(f["member"] for f in flags) == ["m10", "m11"]


def test_zero_median_and_watch_at_three_sd():
    values = [0] * 9 + [10]
    members = [{"name": f"m{i}", "reopened": v} for i, v in enumerate(values)]
    spec = DimensionSpec("repeated_failures", "reopened")

    flags = detect_outliers(members, [spec])

    assert len(flags) == 1
    flag = flags[0]
    assert flag["member"] == "m9"
    assert flag["cohort_median"] == 0.0
    assert flag["z_score"] == 3.0
    assert flag["severity"] == "watch"


def test_flow_explanations_at_novelty_and_cohort_boundaries():
    members = [
        {
            "name": f"m{i}",
            "tenure_weeks": 52.0,
            "criticality": "high",
            "stale_hours": v,
        }
        for i, v in enumerate([0, 0, 0, 8])
    ]
    members[-1]["novelty"] = 0.5
    spec = DimensionSpec(
        "languishing_prs", "stale_hours", threshold_sd=1.0, min_cohort=4
    )

    flags = detect_outliers(members, [spec])

    assert len(flags) == 1
    exonerating = {e["label"]: e["exonerating"] for e in flags[0]["explanations"]}
    assert exonerating.get("novel/greenfield work") is True
    assert "thin cohort" not in exonerating
    assert "high system-criticality" not in exonerating
