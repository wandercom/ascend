"""Team and performance reports include each active roster member once."""

from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ascend import clock
from ascend.db import init_db
from ascend.integrations.window_snapshot import blank_metrics
from ascend.snapshot_days import score_of
from tests.test_reports import (
    _add_snapshot,
    _capture,
    _capture_json,
    isolated_home as isolated_home,
)

PREVIOUS_DAY = "2026-06-02"
DAY = "2026-06-03"


@pytest.fixture
def roster(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (isolated_home / "config.yaml").write_text("timezone: UTC\n")
    monkeypatch.setattr(clock, "now", lambda: datetime(2026, 6, 3, 12, tzinfo=UTC))
    with closing(init_db(isolated_home / "ascend.db")) as conn:
        conn.executemany(
            "INSERT INTO teams (id, name) VALUES (?, ?)",
            [(17, "Dune"), (23, "Fern"), (31, "Cove")],
        )
        conn.commit()
    return isolated_home


def _snapshot(home: Path, member_id: int, day: str = DAY, **counts: int) -> None:
    metrics = blank_metrics({"github": "observed", "linear": "observed"})
    metrics.update(counts)
    _add_snapshot(home, member_id, day, metrics, score_of(metrics))


def test_team_lists_primary_member_without_snapshots(roster: Path) -> None:
    _capture(["roster", "add", "Iri", "--team", "Dune"])
    assert _capture_json(["roster", "show", "Iri"])["extra_teams"] == []

    data = _capture_json(["report", "team", "--team", "Dune"])
    assert data["team"] == "Dune"
    assert data["member_count"] == 1
    assert [m["member"] for m in data["members"]] == ["Iri"]

    output = _capture(["report", "team", "--team", "17"])
    assert "# Team Report — Dune" in output
    assert "**Members:** 1" in output
    assert "| Iri " in output


@pytest.mark.parametrize(("score", "flag", "status", "average"), [
    (None, None, "Quiet", 0.0),
    (None, "pto", "PTO", 0.0),
    (15.0, None, "Active", 15.0),
])
def test_team_primary_member_snapshot_score(
    roster: Path, score: float | None, flag: str | None, status: str, average: float,
) -> None:
    iri = _capture_json(["roster", "add", "Iri", "--team", "Dune"])
    if flag:
        _capture(["roster", "flag", "Iri", flag])
    _add_snapshot(roster, iri["id"], DAY, {"commits_count": 3}, score)

    args = ["report", "team", "--team", "Dune", "--from", DAY, "--to", DAY]
    data = _capture_json(args)
    assert data["member_count"] == 1
    assert data["total_commits"] == 3
    assert data["avg_score"] == average
    member, = data["members"]
    assert member["member"] == "Iri"
    assert member["snapshots"] == 1
    assert member["commits"] == 3
    assert member["status"] == status
    assert member["avg_score"] == average


def test_team_counts_unscored_day_without_changing_performance(roster: Path) -> None:
    iri = _capture_json(["roster", "add", "Iri", "--team", "Dune"])
    metrics = blank_metrics({"github": "observed", "linear": "observed"})
    metrics["commits_count"] = 3
    _add_snapshot(roster, iri["id"], PREVIOUS_DAY, metrics, None)
    _snapshot(roster, iri["id"], DAY, commits_count=10, prs_merged=1)

    filters = ["--team", "17", "--from", PREVIOUS_DAY, "--to", DAY]
    team = _capture_json(["report", "team", *filters])
    member, = team["members"]
    assert member["snapshots"] == 2
    assert member["status"] == "On Track"
    assert member["avg_score"] == team["avg_score"] == 7.5
    assert member["commits"] == team["total_commits"] == 13
    assert member["prs_merged"] == team["total_prs_merged"] == 1

    performance = _capture_json(["report", "performance", *filters])
    assert performance["metrics"]["commits_count"] == 13
    assert performance["status"] == "Unknown"
    assert performance["avg_score"] is None


@pytest.mark.parametrize(("start", "flag", "initial", "at_cutoff", "after_cutoff"), [
    (DAY, None, "Active", "Active", "Quiet"),
    (PREVIOUS_DAY, None, "On Track", "Active", "Quiet"),
    (PREVIOUS_DAY, "pto", "PTO", "PTO", "PTO"),
])
def test_team_status_across_seven_day_cutoff(
    roster: Path, monkeypatch: pytest.MonkeyPatch, start: str, flag: str | None,
    initial: str, at_cutoff: str, after_cutoff: str,
) -> None:
    iri = _capture_json(["roster", "add", "Iri", "--team", "Dune"])
    if flag:
        _capture(["roster", "flag", "Iri", flag])
    _add_snapshot(roster, iri["id"], PREVIOUS_DAY, {"commits_count": 3}, None)
    _add_snapshot(roster, iri["id"], DAY, {"commits_count": 10, "prs_merged": 1}, 15.0)

    def status() -> str:
        data = _capture_json(["report", "team", "--team", "Dune", "--from", start, "--to", DAY])
        member, = data["members"]
        return member["status"]

    assert status() == initial
    monkeypatch.setattr(clock, "now", lambda: datetime(2026, 6, 10, 12, tzinfo=UTC))
    assert status() == at_cutoff
    monkeypatch.setattr(clock, "now", lambda: datetime(2026, 6, 11, 12, tzinfo=UTC))
    assert status() == after_cutoff


def test_performance_by_team_id_for_one_day(roster: Path) -> None:
    nalo = _capture_json(["roster", "add", "Nalo", "--team", "17", "--github", "nalo"])
    _capture(["roster", "add", "Sela", "--team", "Fern"])
    _snapshot(roster, nalo["id"], "2026-06-02", commits_count=7)
    _snapshot(roster, nalo["id"], DAY, commits_count=4)
    _snapshot(roster, nalo["id"], "2026-06-04", commits_count=9)

    args = ["report", "performance", "--team", "17", "--from", DAY, "--to", DAY]
    data = _capture_json(args)
    assert isinstance(data, dict)
    assert data["member"] == "Nalo"
    assert data["member_id"] == nalo["id"]
    assert data["period"] == {"from": DAY, "to": DAY}
    assert data["snapshots_count"] == 1
    assert data["metrics"]["commits_count"] == 4

    output = _capture(args)
    assert "## Nalo" in output
    assert "- Commits: 4" in output.splitlines()
    assert "Sela" not in output


def test_team_counts_primary_and_additional_members_once(roster: Path) -> None:
    ari = _capture_json(["roster", "add", "Ari", "--team", "Fern", "--github", "ari"])
    bex = _capture_json(["roster", "add", "Bex", "--github", "bex"])
    ciri = _capture_json(["roster", "add", "Ciri", "--team", "Fern", "--github", "ciri"])
    _capture(["team", "add", "Fern", "Bex"])
    assert _capture_json(["team", "add", "Fern", "Ciri"])["member"] == "Ciri"
    assert _capture_json(["team", "add", "Cove", "Ciri"])["member"] == "Ciri"
    _snapshot(roster, ari["id"], commits_count=2)
    _snapshot(roster, bex["id"], commits_count=3)
    _snapshot(roster, ciri["id"], commits_count=5)

    data = _capture_json(["report", "team", "--team", "Fern", "--from", DAY, "--to", DAY])
    assert data["member_count"] == 3
    assert data["total_commits"] == 10
    assert sorted((m["member"], m["commits"]) for m in data["members"]) == [
        ("Ari", 2), ("Bex", 3), ("Ciri", 5),
    ]


def test_performance_follows_primary_team_edit(roster: Path) -> None:
    toma = _capture_json(["roster", "add", "Toma", "--team", "Dune"])
    fern = ["report", "performance", "--team", "Fern"]
    assert _capture_json(fern) == []
    _capture(["roster", "edit", "Toma", "--team", "Fern"])
    shown = _capture_json(["roster", "show", "Toma"])
    assert shown["team_name"] == "Fern"
    assert shown["extra_teams"] == []

    data = _capture_json(fern)
    assert isinstance(data, dict)
    assert data["member"] == "Toma"
    assert data["member_id"] == toma["id"]
    assert _capture_json(["report", "performance", "--team", "Dune"]) == []


def test_team_keeps_separate_scores_for_same_name(roster: Path) -> None:
    first = _capture_json(["roster", "add", "Rill", "--team", "Cove", "--github", "rill1"])
    second = _capture_json(["roster", "add", "Rill", "--team", "Cove", "--github", "rill2"])
    assert first["id"] != second["id"]
    added = _capture_json(["team", "add", "Cove", str(second["id"])])
    assert added["member"] == "Rill"
    _snapshot(roster, first["id"], commits_count=2)
    _snapshot(roster, second["id"], commits_count=2, prs_merged=1)

    data = _capture_json(["report", "team", "--team", "Cove", "--from", DAY, "--to", DAY])
    assert data["member_count"] == 2
    assert sorted((m["member"], m["avg_score"]) for m in data["members"]) == [
        ("Rill", 2.0), ("Rill", 7.0),
    ]
    assert data["avg_score"] == 4.5

    rows = _capture_json(["report", "performance", "--team", "31", "--from", DAY, "--to", DAY])
    assert sorted((m["member_id"], m["avg_score"]) for m in rows) == [
        (first["id"], 2.0), (second["id"], 7.0),
    ]


def test_additional_membership_preserves_primary_team(roster: Path) -> None:
    _capture(["roster", "add", "Veli", "--team", "Dune"])
    _capture(["roster", "add", "Lumo", "--team", "Fern"])
    _capture(["team", "add", "Fern", "Veli"])
    _capture(["team", "add", "Fern", "Lumo"])

    data = _capture_json(["report", "performance", "--team", "fErN"])
    assert isinstance(data, list)
    assert sorted(m["member"] for m in data) == ["Lumo", "Veli"]

    primary = _capture_json(["report", "team", "--team", "Dune"])
    assert [m["member"] for m in primary["members"]] == ["Veli"]


@pytest.mark.parametrize("status", ["inactive", "away"])
def test_reports_exclude_inactive_and_unrelated_members(roster: Path, status: str) -> None:
    _capture(["roster", "add", "Nemi", "--team", "Cove"])
    _capture(["roster", "edit", "Nemi", "--status", status])
    _capture(["roster", "add", "Runi"])
    _capture(["team", "add", "Cove", "Runi"])
    _capture(["roster", "edit", "Runi", "--status", status])
    _capture(["roster", "add", "Tavi", "--team", "Dune"])
    _capture(["team", "add", "Fern", "Tavi"])

    data = _capture_json(["report", "team", "--team", "Cove"])
    assert data["member_count"] == 0
    assert data["members"] == []
    assert _capture_json(["report", "performance", "--team", "Cove"]) == []


@pytest.mark.parametrize("command", ["team", "performance"])
@pytest.mark.parametrize("team", ["999", "Lagoon"])
def test_unknown_team_is_an_error(roster: Path, command: str, team: str) -> None:
    data = _capture_json(["report", command, "--team", team])
    assert data == {"error": f"team '{team}' not found"}
