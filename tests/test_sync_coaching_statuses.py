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
from tests.sync_watermark_support import HOUR, START, source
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
