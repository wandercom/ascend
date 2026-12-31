"""Current members retain provider credit and daily snapshots during coaching."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from ascend import clock, config
from ascend.db import init_db
from ascend.integrations import git_history, github, linear
from ascend.sync_state import advance_watermark, get_watermark
from tests.sync_watermark_support import DAY, HOUR, START, source
from tests.test_github_commit_identity import record
from tests.test_integrations import _capture_json, isolated_home as isolated_home
from tests.test_linear_window import page, transition
from tests.test_sync_watermark_backfill import rows
from tests.test_sync_watermark_daily import issue


@pytest.fixture
def history() -> git_history.HistoryRead:
    return git_history.HistoryRead(repo="pond")


@pytest.fixture
def conn(
    isolated_home: Path, history: git_history.HistoryRead, monkeypatch: pytest.MonkeyPatch,
) -> Iterator[sqlite3.Connection]:
    repos = isolated_home / "repos"
    (repos / history.repo / ".git").mkdir(parents=True)
    config.save_config(config.AscendConfig(
        timezone="UTC", default_lookback_hours=12, repos_dir=str(repos), git_workers=1,
        github_org="sample", linear_team_ids=["Mist"], linear_api_key_env="ASCEND_TEST_LINEAR",
        slack_bot_token_env="",
    ))
    monkeypatch.delenv("ASCEND_TEST_LINEAR", raising=False)
    monkeypatch.setattr(clock, "now", lambda: START)
    with (
        closing(init_db(config.DB_PATH)) as db,
        patch.object(github, "_run_cmd", return_value=("[]", "", 0)),
        patch.object(git_history, "read_history", return_value=history),
    ):
        yield db


def roster(conn: sqlite3.Connection, *members: tuple[int, str, str | None, str]) -> None:
    conn.executemany("INSERT INTO members (id, name, github, status) VALUES (?, ?, ?, ?)", members)
    conn.commit()


def commit(handle: str, digit: str) -> dict:
    change = record(digit * 40, START - HOUR, f"Change {digit}", 1, "")
    return dict(change, author_name=handle, author_email=f"{handle}@example.invalid")


def test_full_sync_stores_only_current_members(
    conn: sqlite3.Connection, history: git_history.HistoryRead,
) -> None:
    roster(
        conn,
        (1, "Nelu", "nelu", "active"),
        (2, "Viri", "viri", "pip"),
        (3, "Salo", "salo", "departed"),
    )
    history.records = [commit("viri", "a"), commit("salo", "b")]

    result = _capture_json(["sync"])

    assert sorted(
        (r["member_id"], r["date"], json.loads(r["metrics"])["commits_count"])
        for r in rows(conn)
    ) == [
        (1, "2026-12-04", 0), (2, "2026-12-04", 1),
    ]
    assert sorted(r["member"] for r in result["github"]["results"]) == ["Nelu", "Viri"]


def test_sync_github_reports_both_commits_for_needs_attention(
    conn: sqlite3.Connection, history: git_history.HistoryRead,
) -> None:
    roster(
        conn,
        (1, "Nelu", "nelu", "active"),
        (2, "Orri", "orri", "needs_attention"),
        (3, "Salo", "salo", "inactive"),
    )
    history.records = [commit("orri", "a"), commit("orri", "b")]

    result = _capture_json(["sync", "github"])

    assert sorted(
        (r["member"], r["github"], r["commits_count"], sorted(c["hash"] for c in r["commits"]))
        for r in result["results"]
    ) == [
        ("Nelu", "nelu", 0, []),
        ("Orri", "orri", 2, ["aaaaaaaa", "bbbbbbbb"]),
    ]


def test_pip_snapshot_credits_linear_completion_and_reopening(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    roster(conn, (7, "Telo", None, "pip"))
    monkeypatch.setenv("ASCEND_TEST_LINEAR", "fixture")
    completed = issue(1, START - 2 * HOUR, "Done", "feature")
    reopened = issue(2, START - HOUR, "In Progress", "task")
    for item in (completed, reopened):
        item["assignee"] = {"name": "Telo", "displayName": "Telo"}
    reopened["history"]["nodes"] = [transition(START - HOUR)]

    with patch.object(linear, "_graphql", return_value=page([completed, reopened])):
        _capture_json(["sync", "snapshot"])

    stored = rows(conn)
    assert [(r["member_id"], r["date"]) for r in stored] == [(7, "2026-12-04")]
    metrics = json.loads(stored[0]["metrics"])
    assert (metrics["issues_completed"], metrics["reopened"]) == (1, 1)


def test_backfill_stores_both_quiet_days_for_each_coaching_status(conn: sqlite3.Connection) -> None:
    roster(conn, (2, "Viri", "viri", "pip"), (3, "Orri", "orri", "needs_attention"))

    _capture_json(["sync", "backfill", "--days", "2"])

    assert sorted((r["member_id"], r["date"]) for r in rows(conn)) == [
        (2, "2026-12-02"), (2, "2026-12-03"),
        (3, "2026-12-02"), (3, "2026-12-03"),
    ]


@pytest.mark.parametrize("mark", [None, START - 2 * HOUR], ids=["first", "existing"])
def test_pip_member_snapshot_stores_commit_without_moving_watermark(
    conn: sqlite3.Connection, history: git_history.HistoryRead, mark: datetime | None,
) -> None:
    roster(conn, (1, "Nelu", "nelu", "active"), (17, "Viri", "viri", "pip"))
    if mark is not None:
        assert advance_watermark(conn, "snapshots", mark)
        conn.commit()
    history.records = [commit("viri", "c")]

    result, = _capture_json(["sync", "snapshot", "--member", "17"])

    stored, = rows(conn)
    assert stored["member_id"] == 17
    assert json.loads(stored["metrics"])["commits_count"] == 1
    assert get_watermark(conn, "snapshots") == mark
    source(result["source"], "complete", mark or START - 12 * HOUR, START, mark, False)


def test_current_status_matches_peer_comparison_whitespace(conn: sqlite3.Connection) -> None:
    roster(
        conn,
        (1, "Nelu", None, "active"),
        (2, "Viri", None, "\tPiP\n"),
        (3, "Orri", None, "\r\nNEEDS_ATTENTION\t"),
        (4, "Telo", None, "\u00a0Active\u2003"),
        (5, "Salo", None, "\tdeparted\n"),
        (6, "Miro", None, "needs attention"),
        (7, "Rimu", None, ""),
    )

    _capture_json(["sync", "snapshot"])

    assert sorted(r["member_id"] for r in rows(conn)) == [1, 2, 3, 4]


@pytest.mark.parametrize("active_id", [1, 3])
def test_shared_email_defers_to_author_and_coauthor_handles(
    conn: sqlite3.Connection, history: git_history.HistoryRead, active_id: int,
) -> None:
    roster(conn, (active_id, "Nelu", "nelu", "active"), (2, "Viri", "viri", "pip"))
    shared = "shared@example.invalid"
    conn.execute("UPDATE members SET email = ? WHERE id = ?", (shared, active_id))
    conn.execute("UPDATE members SET personal_email = ? WHERE id = 2", (shared.upper(),))
    conn.commit()
    history.records = [
        dict(commit("Nelu", "a"), author_email=shared, body=f"Co-authored-by: Viri <{shared}>"),
        dict(commit("Visitor", "b"), author_email=shared),
    ]

    result = _capture_json(["sync"])

    assert {
        r["github"]: [c["hash"] for c in r["commits"]] for r in result["github"]["results"]
    } == {"nelu": ["aaaaaaaa"], "viri": []}
    metrics = {r["member_id"]: json.loads(r["metrics"]) for r in rows(conn)}
    assert (metrics[active_id]["commits_count"], metrics[2]["commits_count"]) == (1, 0)
    assert metrics[2]["coauthored_commits"] == 1


def test_unique_email_still_takes_priority_over_author_name(
    conn: sqlite3.Connection, history: git_history.HistoryRead,
) -> None:
    roster(
        conn,
        (1, "Nelu", "nelu", "active"),
        (2, "Viri", "viri", "needs_attention"),
        (3, "Salo", "salo", "departed"),
    )
    alias = "owner@example.invalid"
    conn.execute(
        "UPDATE members SET email = ?, personal_email = ? WHERE id IN (1, 3)",
        (alias, alias.upper()),
    )
    conn.commit()
    history.records = [dict(commit("viri", "a"), author_email=alias)]

    result = _capture_json(["sync", "github"])

    assert {r["github"]: r["commits_count"] for r in result["results"]} == {"nelu": 1, "viri": 0}


def test_member_snapshot_keeps_unique_alias_when_work_email_is_shared(
    conn: sqlite3.Connection, history: git_history.HistoryRead,
) -> None:
    roster(conn, (1, "Nelu", "nelu", "active"), (17, "Viri", "viri", "pip"))
    shared = "shared@example.invalid"
    personal = "personal@example.invalid"
    conn.execute("UPDATE members SET email = ?", (shared,))
    conn.execute("UPDATE members SET personal_email = ? WHERE id = 17", (personal,))
    conn.commit()
    history.records = [
        dict(commit("nelu", "a"), author_email=shared),
        dict(commit("Visitor", "b"), author_email=personal),
    ]

    result = _capture_json(["sync", "--member", "17"])

    member, = result["github"]["results"]
    assert member["github"] == "viri"
    assert [c["hash"] for c in member["commits"]] == ["bbbbbbbb"]
    stored, = rows(conn)
    assert stored["member_id"] == 17
    assert json.loads(stored["metrics"])["commits_count"] == 1
    assert get_watermark(conn, "github") is None
    assert get_watermark(conn, "snapshots") is None


@pytest.mark.parametrize("backfill", [False, True])
def test_exact_linear_assignee_owns_completion_and_reopening(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, backfill: bool,
) -> None:
    roster(conn, (1, "Telora", None, "active"), (2, "Telo", None, "pip"))
    monkeypatch.setenv("ASCEND_TEST_LINEAR", "fixture")
    at = START - (DAY if backfill else HOUR)
    completed = issue(1, at, "Done", "bug")
    reopened = issue(2, at, "In Progress", "task")
    for item in (completed, reopened):
        item["assignee"] = {"name": "TELORA", "displayName": "Telora Vale"}
    reopened["history"]["nodes"] = [transition(at)]

    with patch.object(linear, "_graphql", return_value=page([completed, reopened])):
        result = _capture_json(["sync", "backfill", "--days", "1"] if backfill else ["sync"])

    metrics = {r["member_id"]: json.loads(r["metrics"]) for r in rows(conn)}
    assert (metrics[1]["issues_completed"], metrics[2]["issues_completed"]) == (1, 0)
    assert (metrics[1]["issues_touched"], metrics[2]["issues_touched"]) == (2, 0)
    assert (metrics[1]["reopened"], metrics[2]["reopened"]) == (1, 0)
    if not backfill:
        assert (metrics[1]["issues_in_progress"], metrics[2]["issues_in_progress"]) == (1, 0)
        assert result["linear"]["results"] == [
            {"member": "Telora", "issues": [completed, reopened], "count": 2},
        ]


def test_linear_keeps_partial_match_without_current_exact_assignee(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    roster(conn, (1, "Telo", None, "active"), (2, "Telora", None, "departed"))
    monkeypatch.setenv("ASCEND_TEST_LINEAR", "fixture")
    completed = issue(1, START - HOUR, "Done", "feature")
    completed["assignee"] = {"name": "Telora", "displayName": None}

    with patch.object(linear, "_graphql", return_value=page([completed])):
        result = _capture_json(["sync"])

    assert result["linear"]["results"] == [{"member": "Telo", "issues": [completed], "count": 1}]
    stored, = rows(conn)
    assert stored["member_id"] == 1
    assert json.loads(stored["metrics"])["issues_completed"] == 1


def test_member_filter_checks_other_display_names_before_crediting_reopens(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    roster(conn, (1, "Telora", None, "active"), (17, "Telo", None, "needs_attention"))
    monkeypatch.setenv("ASCEND_TEST_LINEAR", "fixture")
    at = START - HOUR
    other = issue(1, at, "In Progress", "task")
    other["assignee"] = {"name": "Telora Vale", "displayName": "TELORA"}
    own = issue(2, at, "In Progress", "task")
    own["assignee"] = {"name": "Telo"}
    for item in (other, own):
        item["history"]["nodes"] = [transition(at), transition(at)]

    with patch.object(linear, "_graphql", return_value=page([other, own])):
        result = _capture_json(["sync", "--member", "17"])

    assert result["linear"]["results"] == [{"member": "Telo", "issues": [own], "count": 1}]
    stored, = rows(conn)
    assert stored["member_id"] == 17
    assert json.loads(stored["metrics"])["reopened"] == 1
    assert get_watermark(conn, "snapshots") is None
    assert get_watermark(conn, "linear") is None


def test_empty_name_does_not_match_every_linear_issue(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    roster(conn, (1, "Nelu", None, "active"), (2, "", None, "pip"))
    monkeypatch.setenv("ASCEND_TEST_LINEAR", "fixture")
    completed = issue(1, START - HOUR, "Done", "task")
    completed["assignee"] = {"name": "Nelu"}
    unassigned = issue(2, START - HOUR, "Done", "task")
    unassigned["assignee"] = None

    with patch.object(linear, "_graphql", return_value=page([completed, unassigned])):
        result = _capture_json(["sync"])

    assert result["linear"]["results"] == [{"member": "Nelu", "issues": [completed], "count": 1}]
    metrics = {r["member_id"]: json.loads(r["metrics"]) for r in rows(conn)}
    assert (metrics[1]["issues_completed"], metrics[2]["issues_completed"]) == (1, 0)


def test_second_team_failure_keeps_partial_results_attributed_once(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    roster(conn, (1, "Telo", None, "active"), (2, "Telora", None, "needs_attention"))
    settings = config.load_config()
    settings.linear_team_ids = ["Mist", "Dew"]
    config.save_config(settings)
    monkeypatch.setenv("ASCEND_TEST_LINEAR", "fixture")
    completed = issue(1, START - HOUR, "Done", "feature")
    completed["assignee"] = {"name": "Telora"}

    with patch.object(linear, "_graphql", side_effect=[page([completed]), None]):
        result = _capture_json(["sync"])

    assert result["linear"]["results"] == [{"member": "Telora", "issues": [completed], "count": 1}]
    assert rows(conn) == []
    for name in ("linear", "snapshots"):
        source(result["sources"][name], "failed", START - 12 * HOUR, START, None, False)


@pytest.mark.parametrize("assignee,expected", [
    ("Telo", (1, 0, 0)), ("Telora", (0, 1, 0)), ("Rimu", (0, 0, 1)),
])
def test_reopening_uses_assignee_on_the_history_page(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
    assignee: str, expected: tuple[int, int, int],
) -> None:
    roster(
        conn, (1, "Telo", None, "active"), (2, "Telora", None, "pip"), (3, "Rimu", None, "active"),
    )
    monkeypatch.setenv("ASCEND_TEST_LINEAR", "fixture")
    recent = issue(1, START - HOUR, "In Progress", "task")
    recent["assignee"] = {"name": "Telora"}
    history = {
        "id": recent["id"], "assignee": {"name": assignee},
        "history": {"nodes": [transition(START - HOUR)]},
    }

    def fetch(key: str, query: str, variables: dict) -> dict:
        if "assignee" not in variables:
            return page([recent])
        return page([history] if variables["assignee"] in assignee else [])

    with patch.object(linear, "_graphql", fetch):
        _capture_json(["sync", "snapshot"])

    metrics = {r["member_id"]: json.loads(r["metrics"]) for r in rows(conn)}
    assert tuple(metrics[i]["reopened"] for i in (1, 2, 3)) == expected
    assert tuple(metrics[i]["issues_touched"] for i in (1, 2, 3)) == (0, 1, 0)
