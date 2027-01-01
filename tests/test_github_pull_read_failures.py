"""Unreadable pull requests must leave the sync window open for a retry."""

import json
import re
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from ascend import clock, config
from ascend.db import init_db
from ascend.integrations import git_history, github
from ascend.integrations.github_prs import PullRead, read_pull_requests
from ascend.sync_state import get_watermark
from ascend.sync_windows import Window
from tests.test_reports import _capture_json, isolated_home as isolated_home
from tests.test_sync_watermark_backfill import rows

from .sync_watermark_support import HOUR, START, source
from .sync_watermark_support.gh import matches

SLUG = "sample/fern"
WINDOW = Window(since=START, until=START + timedelta(minutes=2))
BLANK = r"blank|empty|whitespace|no output|json|unreadable"
MERGE_TIME = r"merged[_ ]?at|merge.*(?:time|date)|timestamp"


@contextmanager
def replies(*outputs: str | list[dict]) -> Iterator[list[tuple[str, str]]]:
    """Return raw replies or filter and cap a list of pulls in gh result order."""
    pending = iter(outputs)
    calls = []

    def run(cmd: list[str], **options: int) -> tuple[str, str, int]:
        if cmd[0] == "git":
            assert cmd[3] == "fetch"
            return "", "", 0
        assert cmd[:3] == ["gh", "pr", "list"]
        assert cmd[cmd.index("--repo") + 1] == SLUG
        state = cmd[cmd.index("--state") + 1]
        search = cmd[cmd.index("--search") + 1] if "--search" in cmd else ""
        calls.append((state, search))
        output = next(pending, "[]")
        if isinstance(output, list):
            assert state == "merged"
            assert search.startswith("merged:")
            limit = int(cmd[cmd.index("--limit") + 1])
            output = json.dumps([row for row in output if matches(row, search)][:limit])
        return output, "", 0

    with patch.object(github, "_run_cmd", run):
        yield calls


def merged(number: int) -> dict:
    stamp = (START + timedelta(seconds=number)).isoformat().replace("+00:00", "Z")
    return {
        "number": number, "state": "MERGED", "author": {"login": "moss"},
        "createdAt": START.isoformat(), "updatedAt": stamp, "closedAt": stamp,
        "mergedAt": stamp,
    }


def assert_failed(result: PullRead, problem: str) -> None:
    assert result.status == "failed", result.reason
    assert result.reason and SLUG in result.reason
    assert re.search(problem, result.reason, re.I), result.reason
    assert result.merged == []
    assert result.open == []


def test_merged_request_without_output_fails() -> None:
    with replies("") as calls:
        result = read_pull_requests(SLUG, WINDOW, WINDOW.until)
    assert calls[0][0] == "merged"
    assert_failed(result, BLANK)


def test_whitespace_open_reply_after_empty_merged_list_fails() -> None:
    with replies("[]", "   \n") as calls:
        result = read_pull_requests(SLUG, WINDOW, WINDOW.until)
    assert [state for state, _ in calls] == ["merged", "open"]
    assert_failed(result, BLANK)


def test_truncated_json_is_not_an_empty_list() -> None:
    with replies("["):
        result = read_pull_requests(SLUG, WINDOW, WINDOW.until)
    assert_failed(result, r"json|unreadable|invalid")


def test_json_object_is_not_a_list_of_open_pulls() -> None:
    with replies("[]", "{}"):
        result = read_pull_requests(SLUG, WINDOW, WINDOW.until)
    assert_failed(result, r"json|list|array|shape")


def test_missing_merge_time_fails_the_whole_read() -> None:
    row = merged(31)
    del row["mergedAt"]
    with replies(json.dumps([merged(30), row])):
        result = read_pull_requests(SLUG, WINDOW, WINDOW.until)
    assert_failed(result, MERGE_TIME)


def test_null_merge_time_fails_for_a_merged_pull() -> None:
    row = merged(33)
    row["mergedAt"] = None
    with replies(json.dumps([row])):
        result = read_pull_requests(SLUG, WINDOW, WINDOW.until)
    assert_failed(result, MERGE_TIME)


def test_impossible_merge_date_fails_the_read() -> None:
    row = merged(32)
    row["mergedAt"] = "2031-02-30T12:00:00Z"
    with replies(json.dumps([row])):
        result = read_pull_requests(SLUG, WINDOW, WINDOW.until)
    assert_failed(result, MERGE_TIME)


@pytest.mark.parametrize("stamp", [
    "2026-12-04", " 20261204 ", "2026-W49-5", "2026-12-04Z", "2026-12-04+01:00",
])
def test_date_without_a_merge_time_fails_the_read(stamp: str) -> None:
    row = merged(34)
    row["mergedAt"] = stamp
    with replies(json.dumps([merged(30), row])):
        result = read_pull_requests(SLUG, WINDOW, WINDOW.until)
    assert_failed(result, MERGE_TIME)


@pytest.mark.parametrize("stamp", [
    "2026-12-04T00:00:00Z", "2026-12-04 18:00:00", " 2026-12-04t13:00:00.123-05:00 ",
    "20261204T180000Z", "2026-W49-5T18:00+00:00",
])
def test_explicit_merge_time_is_preserved(stamp: str) -> None:
    window = Window(since=START.replace(hour=0), until=WINDOW.until)
    row = merged(34)
    row["createdAt"] = (window.since - HOUR).isoformat()
    row["mergedAt"] = stamp
    row["closedAt"] = stamp
    with replies(json.dumps([row]), "[]"):
        result = read_pull_requests(SLUG, window, window.until)
    assert result.status == "complete", result.reason
    assert result.merged == [row]


def test_blank_half_fails_the_whole_capped_read() -> None:
    capped = [merged(n) for n in range(1, 101)]
    with replies(capped, "", capped) as calls:
        result = read_pull_requests(SLUG, WINDOW, WINDOW.until)
    assert [state for state, _ in calls[:2]] == ["merged", "merged"]
    assert calls[0][1] != calls[1][1]
    assert_failed(result, BLANK)


@pytest.mark.parametrize("omitted", [1, 60, 61])
def test_complete_halves_recover_merges_beyond_the_cap(omitted: int) -> None:
    # Only a retry covering the omitted second can recover the 101st result.
    pulls = [merged(n) for n in range(1, 102) if n != omitted]
    pulls.append(merged(omitted))
    with replies(pulls, pulls, pulls, "[]"):
        result = read_pull_requests(SLUG, WINDOW, WINDOW.until)
    assert result.status == "complete", result.reason
    assert sorted(row["number"] for row in result.merged) == list(range(1, 102))


def test_open_pull_needs_no_merge_time() -> None:
    opened = {"number": 33, "state": "OPEN", "mergedAt": None}
    with replies("[]", json.dumps([opened])):
        result = read_pull_requests(SLUG, WINDOW, WINDOW.until)
    assert result.status == "complete", result.reason
    assert result.merged == []
    assert result.open == [opened]


def test_blank_reply_preserves_watermarks_and_snapshots(isolated_home: Path) -> None:
    assert_preserves_watermarks_and_snapshots(isolated_home, "")


def test_date_only_reply_preserves_watermarks_and_snapshots(isolated_home: Path) -> None:
    row = merged(34)
    row["mergedAt"] = START.date().isoformat()
    assert_preserves_watermarks_and_snapshots(isolated_home, json.dumps([row]))


def assert_preserves_watermarks_and_snapshots(isolated_home: Path, reply: str) -> None:
    repos = isolated_home / "repos"
    (repos / "fern" / ".git").mkdir(parents=True)
    config.save_config(config.AscendConfig(
        timezone="UTC", repos_dir=str(repos), github_org="sample", git_workers=1,
        default_lookback_hours=1, linear_api_key_env="ASCEND_TEST_LINEAR",
        slack_bot_token_env="ASCEND_TEST_SLACK",
    ))
    with (
        closing(init_db(isolated_home / "ascend.db")) as conn,
        patch.object(git_history, "_run", return_value=("", "", 0)),
    ):
        conn.execute("INSERT INTO members (name, github) VALUES ('Moss', 'moss')")
        conn.commit()
        with patch.object(clock, "now", return_value=START), replies("[]", "[]"):
            first = _capture_json(["sync"])
        for name in ("github", "snapshots"):
            source(first["sources"][name], "complete", START - HOUR, START, START, True)
            assert get_watermark(conn, name) == START
        before = rows(conn)
        assert len(before) == 1

        with patch.object(clock, "now", return_value=START + HOUR), replies(reply) as calls:
            result = _capture_json(["sync"])
        assert calls[0][0] == "merged"
        assert rows(conn) == before
        for name in ("github", "snapshots"):
            assert get_watermark(conn, name) == START
            source(result["sources"][name], "failed", START, START + HOUR, START, False)
        assert SLUG in result["sources"]["github"]["reason"]
