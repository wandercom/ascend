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
from ascend.integrations.github_window import GithubRead
from ascend.sync_state import advance_watermark, get_watermark
from ascend.sync_windows import Window
from tests import test_linear_issue_history_pages as history_pages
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
        return page([
            i for i in recent
            if name.lower() in ((i.get("assignee") or {}).get("name") or "").lower()
        ])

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


def test_shared_email_does_not_override_the_authors_handle(
    conn: sqlite3.Connection, commits: list[dict],
) -> None:
    roster(conn, NIVA, PAVO)
    conn.execute("UPDATE members SET email = 'REED17@example.invalid' WHERE id = 16")
    conn.execute("UPDATE members SET email = 'pond@example.invalid' WHERE id = 17")
    conn.commit()
    at = MIDNIGHT + 9 * HOUR
    commits.extend([
        commit("a" * 40, at, "NIVA7", "reed17@example.invalid"),
        commit("b" * 40, at, "pavo7", "reed17@example.invalid"),
        # An unshared work address still takes precedence over the author name.
        commit("c" * 40, at, "niva7", "pond@example.invalid"),
    ])

    result = _capture_json(["sync", "--since", "2026-05-12"])
    by_member = {
        r["member"]: sorted(c["hash"] for c in r["commits"])
        for r in result["github"]["results"]
    }
    assert "cccccccc" in by_member["Pavo"]
    assert by_member == {"Niva": ["aaaaaaaa"], "Pavo": ["bbbbbbbb", "cccccccc"]}
    assert {r["member_id"]: json.loads(r["metrics"])["commits_count"] for r in rows(conn)} == {
        16: 1, 17: 2,
    }


def test_shared_email_is_independent_of_roster_order_and_trailer_case(
    conn: sqlite3.Connection, commits: list[dict],
) -> None:
    roster(conn, (20, "Niva", "active", "niva7", " pond@example.invalid "), SUMI)
    conn.execute("UPDATE members SET email = 'POND@example.invalid' WHERE id = 18")
    conn.commit()
    at = MIDNIGHT + 9 * HOUR
    commits.extend([
        dict(commit("a" * 40, at, "Sumi7", "pond@example.invalid"),
             body="Co-authored-by: Niva7 <POND@example.invalid>\n"),
        commit("b" * 40, at, "Unknown", "pond@example.invalid"),
    ])
    result = _capture_json(["sync", "github", "--since", "2026-05-12"])
    assert {r["member"]: (r["commits_count"], r["coauthored_commits"])
            for r in result["results"]} == {"Sumi": (1, 0), "Niva": (0, 1)}


def test_repeated_alias_for_one_handle_still_identifies_its_owner(
    conn: sqlite3.Connection, commits: list[dict],
) -> None:
    roster(conn, NIVA, PAVO, (18, "Sumi", "needs_attention", None, "reed17@example.invalid"))
    conn.execute("UPDATE members SET email = 'REED17@example.invalid' WHERE id = 17")
    conn.commit()
    commits.append(commit("a" * 40, MIDNIGHT + 9 * HOUR, "niva7", "reed17@example.invalid"))
    result = _capture_json(["sync", "github", "--since", "2026-05-12"])
    assert {r["member"]: r["commits_count"] for r in result["results"]} == {"Niva": 0, "Pavo": 1}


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


@pytest.mark.parametrize("display", ["pavo Reed", "PAVO"])
def test_linear_ignores_a_departed_assignee_with_an_overlapping_name(
    conn: sqlite3.Connection, display: str,
) -> None:
    roster(conn, PAVO, (19, "Pavo Reed", "departed", "reed7", None))
    at = MIDNIGHT + 9 * HOUR
    current = lum_issue(4, "PAVO", at, "Done")
    departed = lum_issue(8, "pavo Reed", at)
    departed["assignee"]["displayName"] = display
    departed["history"]["nodes"] = [transition(at)]

    with serve(current, departed) as requested:
        result = _capture_json(["sync", "--since", "2026-05-12"])

    assert requested == ["Pavo"]
    stored, = rows(conn)
    assert stored["member_id"] == 17
    metrics = json.loads(stored["metrics"])
    assert metrics["issues_completed"] == 1
    assert (metrics["issues_touched"], metrics["issues_in_progress"], metrics["reopened"]) == (
        1, 0, 0,
    )
    entry, = result["linear"]["results"]
    assert entry["member"] == "Pavo"
    assert [i["identifier"] for i in entry["issues"]] == ["LUM-4"]


def test_linear_follows_only_the_matching_assignees_issue_history(
    conn: sqlite3.Connection,
) -> None:
    roster(conn, PAVO, (19, "Pavo Reed", "departed", None, None))
    departed = dict(history_pages.issue(8, cursor="next"), assignee={"name": "Pavo Reed"})
    current = dict(history_pages.issue(4, cursor="next"), assignee={"name": "Pavo"})
    pages = {None: page([departed], "more"), "more": page([current])}
    last = history_pages.issue(4, transition(MIDNIGHT + HOUR))
    with (
        patch.object(sync_sources, "linear_setup", return_value=("fixture", ["LUM"], None)),
        history_pages.serve(pages, {(current["id"], "next"): last}),
    ):
        _capture_json(["sync", "snapshot", "--since", "2026-05-12"])
    stored, = rows(conn)
    assert stored["member_id"] == 17
    assert json.loads(stored["metrics"])["reopened"] == 1


def test_linear_backfill_keeps_overlapping_current_assignees_separate(
    conn: sqlite3.Connection,
) -> None:
    roster(conn, SUMI, (16, "Kasumi", "active", "kasumi7", None),
           (19, "Sumi Vale", "departed", None, None))
    at = MIDNIGHT - HOUR
    issues = [lum_issue(n, name, at) for n, name in enumerate(("Sumi", "Kasumi", "Sumi Vale"), 1)]
    for item in issues:
        item["history"]["nodes"] = [transition(at)]
    with serve(*issues) as requested:
        _capture_json(["sync", "backfill", "--days", "1"])
    assert sorted(requested) == ["Kasumi", "Sumi"]
    stored = {r["member_id"]: json.loads(r["metrics"]) for r in rows(conn)}
    assert set(stored) == {16, 18}
    for metrics in stored.values():
        assert (metrics["issues_touched"], metrics["reopened"]) == (1, 1)
    assert get_watermark(conn, "snapshots") is None


def test_linear_preserves_unambiguous_partial_names_and_display_names(
    conn: sqlite3.Connection,
) -> None:
    roster(conn, NIVA, PAVO)
    at = MIDNIGHT + HOUR
    partial = lum_issue(1, "Niva Moss", at)
    partial["history"]["nodes"] = [transition(at)]
    display = dict(lum_issue(2, "Alias", at), assignee={"name": None, "displayName": "NIVA"})
    unassigned = dict(lum_issue(3, "Unassigned", at), assignee=None)
    with serve(partial, display, unassigned):
        result = _capture_json(["sync", "--since", "2026-05-12"])
    entry, = result["linear"]["results"]
    assert entry["member"] == "Niva"
    assert [i["assignee"] for i in entry["issues"]] == [partial["assignee"], display["assignee"]]
    stored = {r["member_id"]: json.loads(r["metrics"]) for r in rows(conn)}
    assert (stored[16]["issues_touched"], stored[16]["reopened"]) == (2, 1)
    assert (stored[17]["issues_touched"], stored[17]["reopened"]) == (0, 0)


def test_linear_keeps_the_more_specific_partial_name(conn: sqlite3.Connection) -> None:
    roster(conn, (16, "Kasumi", "active", "kasumi7", None), SUMI)
    at = MIDNIGHT + HOUR
    item = lum_issue(1, "Kasumi Moss", at)
    item["history"]["nodes"] = [transition(at)]
    with serve(item):
        result = _capture_json(["sync", "--since", "2026-05-12"])
    assert [(r["member"], r["count"]) for r in result["linear"]["results"]] == [("Kasumi", 1)]
    assert {r["member_id"]: json.loads(r["metrics"])["reopened"] for r in rows(conn)} == {
        16: 1, 18: 0,
    }


def test_linear_uses_the_roster_from_the_start_of_the_run(conn: sqlite3.Connection) -> None:
    roster(conn, NIVA, PAVO)
    item = lum_issue(1, "Niva", MIDNIGHT + HOUR)
    item["history"]["nodes"] = [transition(MIDNIGHT + HOUR)]
    read = sync_sources.github_read

    def rename_during_read(run: sync_sources.SyncRun, window: Window) -> GithubRead:
        conn.execute("UPDATE members SET name = 'Iris' WHERE id = 16")
        conn.commit()
        return read(run, window)

    with serve(item) as requested, patch.object(sync_sources, "github_read", rename_during_read):
        result = _capture_json(["sync", "--since", "2026-05-12"])
    assert sorted(requested) == ["Niva", "Pavo"]
    assert [(r["member"], r["count"]) for r in result["linear"]["results"]] == [("Niva", 1)]
    assert {r["member_id"]: json.loads(r["metrics"])["reopened"] for r in rows(conn)} == {
        16: 1, 17: 0,
    }


def test_failed_history_after_a_matching_issue_keeps_both_watermarks(
    conn: sqlite3.Connection,
) -> None:
    roster(conn, NIVA, PAVO)
    mark = MIDNIGHT + 8 * HOUR
    for name in ("linear", "snapshots"):
        assert advance_watermark(conn, name, mark)
    conn.commit()
    item = lum_issue(1, "Niva", mark + HOUR)
    item["history"]["nodes"] = [transition(mark + HOUR)]
    pages = iter([page([], "repeated"), page([], "repeated")])

    def graphql(api_key: str, query: str, variables: dict, **options: int) -> dict:
        if "assignee" not in variables:
            return page([item])
        if variables["assignee"] == "Niva":
            return page([item])
        return next(pages, page([]))

    with (
        patch.object(sync_sources, "linear_setup", return_value=("fixture", ["LUM"], None)),
        patch.object(linear, "_graphql", graphql),
    ):
        result = _capture_json(["sync"])
    for name in ("linear", "snapshots"):
        source(result["sources"][name], "failed", mark, NOON, mark, False)
        assert get_watermark(conn, name) == mark
    assert rows(conn) == []
    assert "repeated endCursor" in result["sources"]["linear"]["reason"]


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
