"""Roster-wide sync includes members in coaching and excludes departed members."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from ascend import clock, config
from ascend.commands import sync_sources
from ascend.db import init_db
from ascend.integrations import git_history, github, linear
from ascend.sync_state import advance_watermark, get_watermark
from tests.test_github_commit_identity import record
from tests.test_integrations import _capture_json, isolated_home as isolated_home
from tests.test_linear_window import page, transition
from tests.test_sync_watermark_backfill import rows
from tests.test_sync_watermark_daily import issue

from .sync_watermark_support import HOUR, source, utc

MIDNIGHT = datetime(2026, 5, 12, tzinfo=UTC)
NOON = MIDNIGHT + 12 * HOUR
NIVA = (16, "Niva", "active", "niva7", None)
PAVO = (17, "Pavo", "pip", "pavo7", "reed17@example.invalid")
SUMI = (18, "Sumi", "needs_attention", "sumi7", None)
DARO = (19, "Daro", "departed", "daro7", None)


@pytest.fixture
def commits() -> list[dict]:
    return []


@pytest.fixture
def conn(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, commits: list[dict],
) -> Iterator[sqlite3.Connection]:
    repos = isolated_home / "repos"
    (repos / "pond" / ".git").mkdir(parents=True)
    config.save_config(config.AscendConfig(
        timezone="UTC", repos_dir=str(repos), github_org="sample", git_workers=1,
        linear_api_key_env="", slack_bot_token_env="",
    ))
    monkeypatch.setattr(clock, "now", lambda: NOON)

    # Supply raw history so the real reader must match the identities sync sends.
    def read_history(repo: Path, *_: object) -> git_history.HistoryRead:
        return git_history.HistoryRead(repo=repo.name, records=commits)

    with (
        patch.object(github, "_run_cmd", return_value=("[]", "", 0)),
        patch.object(git_history, "read_history", read_history),
        closing(init_db(config.DB_PATH)) as db,
    ):
        yield db


def roster(conn: sqlite3.Connection, *members: tuple) -> None:
    conn.executemany(
        "INSERT INTO members (id, name, status, github, personal_email) VALUES (?, ?, ?, ?, ?)",
        members,
    )
    conn.commit()


def commit(sha: str, at: datetime, author: str, email: str = "other@example.invalid") -> dict:
    return dict(record(sha, at, "Plant reeds", 1, ""), author_name=author, author_email=email)


def lum_issue(number: int, name: str, at: datetime, state: str = "In Progress") -> dict:
    return dict(issue(number, at, state, "task"), identifier=f"LUM-{number}",
                assignee={"name": name, "displayName": name})


@contextmanager
def serve(*issues: dict) -> Iterator[list[str]]:
    """Team queries see all recent issues. History is fetched by assignee."""
    requested: list[str] = []

    def graphql(api_key: str, query: str, variables: dict, **options: int) -> dict:
        recent = [i for i in issues if utc(i["updatedAt"]) >= utc(variables["after"])]
        if "assignee" not in variables:
            return page([{k: v for k, v in i.items() if k != "history"} for i in recent])
        name = variables["assignee"]
        requested.append(name)
        return page([i for i in recent if i["assignee"]["name"] == name])

    with (
        patch.object(sync_sources, "linear_setup", return_value=("fixture", ["LUM"], None)),
        patch.object(linear, "_graphql", graphql),
    ):
        yield requested


def test_full_sync_stores_one_snapshot_per_current_member(conn: sqlite3.Connection) -> None:
    roster(conn, NIVA, PAVO, SUMI, DARO)
    with (
        serve() as requested,
        patch.object(sync_sources, "read_github", wraps=sync_sources.read_github) as read,
    ):
        result = _capture_json(["sync", "--since", "2026-05-12"])

    assert sorted(
        (r["member_id"], r["date"], utc(r["window_start"]), utc(r["window_end"]))
        for r in rows(conn)
    ) == [(mid, "2026-05-12", MIDNIGHT, NOON) for mid in (16, 17, 18)]
    current = ["Niva", "Pavo", "Sumi"]
    assert sorted(r["member_name"] for r in result["snapshots"]) == current
    assert sorted(r["member"] for r in result["github"]["results"]) == current
    assert sorted(m["github"] for m in read.call_args.args[0]) == ["niva7", "pavo7", "sumi7"]
    assert sorted(requested) == current
    source(result["sources"]["snapshots"], "complete", MIDNIGHT, NOON, NOON, True)


def test_github_credits_both_commits_to_sumi(
    conn: sqlite3.Connection, commits: list[dict],
) -> None:
    roster(conn, SUMI, DARO, (20, "Liri", "unverified", "liri7", None))
    commits.extend([
        commit("a" * 40, MIDNIGHT + 9 * HOUR, "sumi7"),
        commit("b" * 40, MIDNIGHT + 10 * HOUR, "sumi7"),
    ])

    data = _capture_json(["sync", "github", "--since", "2026-05-12"])
    source(data["source"], "complete", MIDNIGHT, NOON, NOON, True)
    results = data["results"]
    assert [(r["member"], r["github"]) for r in results] == [("Sumi", "sumi7")]
    assert sorted(c["hash"] for c in results[0]["commits"]) == ["aaaaaaaa", "bbbbbbbb"]
    assert results[0]["commits_count"] == 2


def test_linear_returns_only_pavos_issue(conn: sqlite3.Connection) -> None:
    roster(conn, PAVO, DARO)
    at = MIDNIGHT + 9 * HOUR
    with serve(lum_issue(4, "Pavo", at), lum_issue(8, "Daro", at)) as requested:
        data = _capture_json(["sync", "linear", "--since", "2026-05-12"])

    source(data["source"], "complete", MIDNIGHT, NOON, NOON, True)
    results = data["results"]
    assert [(r["member"], r["count"]) for r in results] == [("Pavo", 1)]
    assert [i["identifier"] for i in results[0]["issues"]] == ["LUM-4"]
    assert requested == ["Pavo"]


def test_snapshot_counts_linear_history_without_a_github_handle(conn: sqlite3.Connection) -> None:
    roster(conn, (17, "Pavo", "pip", None, None))
    completed = lum_issue(4, "Pavo", MIDNIGHT + 9 * HOUR, "Done")
    reopened = lum_issue(8, "Pavo", MIDNIGHT + 10 * HOUR)
    reopened["history"]["nodes"] = [transition(MIDNIGHT + 10 * HOUR)]
    with serve(completed, reopened):
        _capture_json(["sync", "snapshot", "--since", "2026-05-12"])

    stored = rows(conn)
    assert [r["member_id"] for r in stored] == [17]
    metrics = json.loads(stored[0]["metrics"])
    assert (metrics["issues_completed"], metrics["reopened"]) == (1, 1)


def test_backfill_stores_both_quiet_days_for_each_current_member(conn: sqlite3.Connection) -> None:
    roster(conn, PAVO, SUMI, DARO)
    _capture_json(["sync", "backfill", "--days", "2"])

    assert sorted((r["member_id"], r["date"]) for r in rows(conn)) == [
        (17, "2026-05-10"), (17, "2026-05-11"),
        (18, "2026-05-10"), (18, "2026-05-11"),
    ]
    assert get_watermark(conn, "snapshots") is None


def test_backfill_preserves_the_day_stored_before_coaching(
    conn: sqlite3.Connection, commits: list[dict],
) -> None:
    roster(conn, (17, "Pavo", "active", "pavo7", "reed17@example.invalid"))
    commits.append(commit("d" * 40, MIDNIGHT - HOUR, "pavo7"))
    _capture_json(["sync", "backfill", "--days", "1"])
    original, = rows(conn)
    assert json.loads(original["metrics"])["commits_count"] == 1

    conn.execute("UPDATE members SET status = 'pip' WHERE id = 17")
    conn.commit()
    # A later read with no activity must not erase yesterday's credit.
    commits.clear()
    _capture_json(["sync", "backfill", "--days", "2"])
    stored = rows(conn)
    assert stored[:1] == [original]
    assert [(r["member_id"], r["date"]) for r in stored[1:]] == [(17, "2026-05-10")]


def test_member_snapshot_matches_personal_email_and_keeps_watermark(
    conn: sqlite3.Connection, commits: list[dict],
) -> None:
    roster(conn, NIVA, PAVO, SUMI)
    mark = MIDNIGHT + 8 * HOUR
    assert advance_watermark(conn, "snapshots", mark)
    conn.commit()
    commits.append(commit("c" * 40, MIDNIGHT + 9 * HOUR, "Reed", "reed17@example.invalid"))

    results = _capture_json(["sync", "snapshot", "--member", "17"])
    stored = rows(conn)
    assert [r["member_id"] for r in stored] == [17]
    assert [r["member_id"] for r in results] == [17]
    assert (utc(stored[0]["window_start"]), utc(stored[0]["window_end"])) == (mark, NOON)
    assert get_watermark(conn, "snapshots") == mark
    source(results[0]["source"], "complete", mark, NOON, mark, False)
    assert json.loads(stored[0]["metrics"])["commits_count"] == 1
