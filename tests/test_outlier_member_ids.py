"""Outlier ownership when two members share a display name (§4, §8)."""

from __future__ import annotations

import re
from contextlib import closing
from pathlib import Path

import pytest

from ascend.analysis import investigation as inv
from ascend.analysis.outliers import DimensionSpec, detect_outliers
from ascend.db import get_connection
from ascend.integrations.window_snapshot import blank_metrics
from ascend.snapshot_days import score_of
from tests.sync_watermark_support import START
from tests.test_analysis_peer_comparison import _profile
from tests.test_report_analysis_peer_scope import workspace as workspace
from tests.test_reports import (
    _add_snapshot, _capture, _capture_json, isolated_home as isolated_home,
)

ONE_SPIKE = [9, 0, 0, 0, 0, 0]


def _cohort(reopened: list[int]) -> list[dict]:
    return [
        dict(_profile(mid, "Zeri" if mid in (31, 32) else f"peer{mid}"), reopened=count)
        for mid, count in enumerate(reopened, start=31)
    ]


def _seed(home: Path, reopened: list[int], *, stale_member: int | None = None) -> None:
    # A roster edit can leave two names identical. Snapshots stay keyed by member ID.
    members = _cohort(reopened)
    with closing(get_connection(home / "ascend.db")) as conn, conn:
        for member in members:
            mid = member["member_id"]
            conn.execute(
                "INSERT INTO members (id, name, title, github) VALUES (?, ?, ?, ?)",
                (mid, member["name"], member["title"], f"handle{mid}"),
            )
            conn.execute(
                "INSERT INTO member_flags (member_id, flag) VALUES (?, 'criticality:standard')",
                (mid,),
            )

    for member in members:
        mid = member["member_id"]
        metrics = blank_metrics({"github": "observed", "linear": "observed"})
        metrics.update(
            reopened=member["reopened"], issues_touched=9, open_prs=1, prs_opened=1,
            stale_hours=48.0 if mid == stale_member else 0.0,
        )
        _add_snapshot(home, mid, START.date().isoformat(), metrics, score_of(metrics))


def test_detector_keeps_the_spiking_member_id() -> None:
    spec = DimensionSpec("repeated_failures", "reopened")
    flag, = detect_outliers(_cohort(ONE_SPIKE), [spec])

    assert flag["member"] == "Zeri"
    assert flag["member_id"] == 31


def test_detector_still_flags_members_without_ids() -> None:
    members = _cohort(ONE_SPIKE)
    for member in members:
        del member["member_id"]
    spec = DimensionSpec("repeated_failures", "reopened")

    flag, = detect_outliers(members, [spec])

    assert flag["member"] == "Zeri"
    assert flag["dimension"] == "repeated_failures"
    assert flag["value"] == 9


@pytest.mark.parametrize("reopened, owner, name", [
    (ONE_SPIKE, 31, "Zeri"),
    ([0, 9, 0, 0, 0, 0], 32, "Zeri"),
    ([0, 0, 0, 0, 0, 9], 36, "peer36"),
])
def test_outlier_json_identifies_the_owner(
    workspace: Path, reopened: list[int], owner: int, name: str,
) -> None:
    _seed(workspace, reopened)
    flag, = _capture_json(["coach-outliers"])["anomalies"]

    assert flag["dimension"] == "repeated_failures"
    assert flag["member"] == name
    assert flag["member_id"] == owner


def test_flag_id_points_to_the_first_zeri(workspace: Path) -> None:
    _seed(workspace, ONE_SPIKE)
    flag, = _capture_json(["coach-outliers"])["anomalies"]

    with closing(get_connection(workspace / "ascend.db")) as conn:
        stored, = inv.open_flags(conn)
    assert stored["id"] == flag["flag_id"]
    assert stored["dimension"] == "repeated_failures"
    assert stored["member_id"] == 31


def test_two_reopening_spikes_persist_once_per_member(workspace: Path) -> None:
    _seed(workspace, [9, 9] + [0] * 10)
    anomalies = _capture_json(["coach-outliers"])["anomalies"]

    with closing(get_connection(workspace / "ascend.db")) as conn:
        flags = inv.open_flags(conn)
    assert sorted((f["dimension"], f["member_id"]) for f in flags) == [
        ("repeated_failures", 31),
        ("repeated_failures", 32),
    ]
    assert sorted((f["member_id"], f["flag_id"]) for f in anomalies) == sorted(
        (f["member_id"], f["id"]) for f in flags
    )


def test_text_identifies_each_zeri_under_the_right_dimension(workspace: Path) -> None:
    _seed(workspace, ONE_SPIKE, stale_member=32)
    text = _capture(["coach-outliers"])

    for dimension, owner in [("repeated_failures", "31"), ("languishing_prs", "32")]:
        section, = [s for s in text.split("\n## ") if s.startswith(dimension)]
        assert "Zeri" in section
        assert set(re.findall(r"\b(?:31|32)\b", section)) == {owner}, section


def test_context_verdict_stays_with_the_reopening_owner(workspace: Path) -> None:
    _seed(workspace, ONE_SPIKE, stale_member=32)
    flags = _capture_json(["coach-outliers"])["anomalies"]
    ids = {f["dimension"]: f["flag_id"] for f in flags}
    _capture_json([
        "coach-investigate", str(ids["repeated_failures"]),
        "--why", "Issues reopened during a migration", "--verdict", "context",
    ])

    with closing(get_connection(workspace / "ascend.db")) as conn:
        rows = conn.execute(
            """SELECT f.member_id, f.dimension, f.id, f.status, i.verdict
               FROM flags f LEFT JOIN investigations i ON i.flag_id = f.id
               ORDER BY f.member_id"""
        ).fetchall()
    assert [tuple(row) for row in rows] == [
        (31, "repeated_failures", ids["repeated_failures"], "investigated", "context"),
        (32, "languishing_prs", ids["languishing_prs"], "open", None),
    ]
