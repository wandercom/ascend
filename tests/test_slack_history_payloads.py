"""Offline checks for bounded Slack history and the stored sync watermark."""

import re
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from ascend.commands.sync_sources import SyncRun
from ascend.config import AscendConfig
from ascend.db import init_db
from ascend.integrations import slack
from ascend.sync_state import advance_watermark, get_watermark
from ascend.sync_windows import WindowRequest

from .sync_watermark_support import source
from .test_slack_cursor_progress import HISTORY, LOOKUP, read

START = datetime.fromtimestamp(100, UTC)
END = datetime.fromtimestamp(200, UTC)
FERN = {"ok": True, "channels": [{"name": "fern", "id": "C1"}]}
BROOK = {"ok": True, "channels": [{"name": "brook", "id": "C2"}]}
FIRST_PAGE = {
    "ok": True, "messages": [{"ts": "125"}], "has_more": True,
    "response_metadata": {"next_cursor": "older"},
}


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SyncRun]:
    config = AscendConfig(slack_channels=["fern"])
    monkeypatch.setenv(config.slack_bot_token_env, "fixture")
    with closing(init_db(tmp_path / "ascend.db")) as conn:
        assert advance_watermark(conn, "slack", START)
        conn.commit()
        yield SyncRun(
            conn=conn, config=config, zone=UTC, run_start=END,
            request=WindowRequest(), roster=[],
        )


def read_page(run: SyncRun, page: dict) -> dict:
    result, calls = read(run, [FERN, page])
    assert calls == [(LOOKUP, None), (HISTORY, None)]
    return result


def assert_fern_failed(run: SyncRun, result: dict) -> None:
    source(result["source"], "failed", START, END, START, False)
    assert get_watermark(run.conn, "slack") == START
    assert result["channels"], result["source"]
    fern = result["channels"][0]
    assert fern["channel"] == "fern"
    error = fern["error"]
    assert error and re.search(r"history|message|timestamp|\bts\b", error, re.I), fern
    assert "fern" in result["source"]["reason"]
    assert error in result["source"]["reason"]


def test_missing_messages_keeps_watermark(run: SyncRun) -> None:
    result = read_page(run, {"ok": True})
    assert_fern_failed(run, result)


def test_empty_object_instead_of_messages_fails_source(run: SyncRun) -> None:
    result = read_page(run, {"ok": True, "messages": {}})
    assert_fern_failed(run, result)


def test_null_messages_returns_channel_error(run: SyncRun) -> None:
    result = read_page(run, {"ok": True, "messages": None})
    assert_fern_failed(run, result)


def test_non_object_message_returns_channel_error(run: SyncRun) -> None:
    result = read_page(run, {"ok": True, "messages": [None]})
    assert_fern_failed(run, result)


def test_missing_timestamp_is_not_observed_activity(run: SyncRun) -> None:
    page = {"ok": True, "messages": [{"text": "Release notes", "reply_count": 3}]}
    result = read_page(run, page)
    assert_fern_failed(run, result)
    fern, = result["channels"]
    assert fern["message_count"] == 0
    assert fern["active_threads"] == 0
    assert fern["notable"] == []


def test_null_timestamp_after_valid_message_fails_source(run: SyncRun) -> None:
    page = {"ok": True, "messages": [{"ts": "150"}, {"ts": None}]}
    result = read_page(run, page)
    assert_fern_failed(run, result)


def test_unreadable_timestamp_on_second_page_keeps_watermark(run: SyncRun) -> None:
    last = {"ok": True, "messages": [{"ts": "yesterday"}]}
    result, calls = read(run, [FERN, FIRST_PAGE, last])
    assert calls == [(LOOKUP, None), (HISTORY, None), (HISTORY, "older")]
    assert_fern_failed(run, result)


def test_missing_messages_on_second_page_keeps_watermark(run: SyncRun) -> None:
    result, calls = read(run, [FERN, FIRST_PAGE, {"ok": True}])
    assert calls == [(LOOKUP, None), (HISTORY, None), (HISTORY, "older")]
    assert_fern_failed(run, result)


@pytest.mark.parametrize("stamp", ["NaN", "Infinity", "-Infinity"])
def test_nonfinite_timestamp_returns_channel_error(run: SyncRun, stamp: str) -> None:
    result = read_page(run, {"ok": True, "messages": [{"ts": stamp}]})
    assert_fern_failed(run, result)


def test_bad_timestamp_in_fern_does_not_hide_brook(run: SyncRun) -> None:
    run.config.slack_channels.append("brook")
    bad = {"ok": True, "messages": [{"ts": "yesterday"}]}
    good = {"ok": True, "messages": [{"ts": "150"}, {"ts": "130"}]}
    result, calls = read(run, [FERN, bad, BROOK, good])
    assert calls == [(LOOKUP, None), (HISTORY, None), (LOOKUP, None), (HISTORY, None)]
    assert_fern_failed(run, result)
    _, brook = result["channels"]
    assert brook["channel"] == "brook"
    assert brook["error"] is None
    assert brook["message_count"] == 2
    assert "brook" not in result["source"]["reason"]


def test_empty_messages_advances_watermark(run: SyncRun) -> None:
    result = read_page(run, {"ok": True, "messages": []})
    fern, = result["channels"]
    assert fern["error"] is None
    assert fern["message_count"] == 0
    source(result["source"], "complete", START, END, END, True)
    assert get_watermark(run.conn, "slack") == END


def test_empty_page_follows_cursor_and_respects_window(run: SyncRun) -> None:
    first = FIRST_PAGE | {"messages": []}
    last = {"ok": True, "messages": [{"ts": "200"}, {"ts": "100", "reply_count": 3}]}
    result, calls = read(run, [FERN, first, last])
    assert calls == [(LOOKUP, None), (HISTORY, None), (HISTORY, "older")]
    fern, = result["channels"]
    assert fern["error"] is None
    assert fern["message_count"] == 1
    assert fern["active_threads"] == 1
    source(result["source"], "complete", START, END, END, True)
    assert get_watermark(run.conn, "slack") == END


def test_open_ended_history_still_accepts_missing_timestamp() -> None:
    page = {"ok": True, "messages": [{"text": "Release notes"}]}
    with patch.object(slack, "_api", side_effect=[FERN, page]) as api:
        result = slack.fetch_channel_activity("fixture", "fern", START)
    assert api.call_count == 2
    assert "latest" not in api.call_args.args[2]
    assert result["error"] is None
    assert result["message_count"] == 1
