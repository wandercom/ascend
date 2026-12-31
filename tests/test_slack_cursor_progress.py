"""Offline checks for Slack pagination and the stored sync watermark."""

import re
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from ascend.commands.sync_sources import SyncRun, slack_source
from ascend.config import AscendConfig
from ascend.db import init_db
from ascend.integrations import slack
from ascend.sync_state import advance_watermark, get_watermark
from ascend.sync_windows import WindowRequest

from .sync_watermark_support import HOUR, source

START = datetime(2026, 8, 3, 9, tzinfo=UTC)
END = START + HOUR
LOOKUP = "users.conversations"
HISTORY = "conversations.history"
POND = {"ok": True, "channels": [{"name": "pond", "id": "C2"}]}
MESSAGE = {"ts": str(START.replace(minute=30).timestamp()), "text": "Morning notes"}
LAST_PAGE = {
    "ok": True, "messages": [MESSAGE], "has_more": False,
    "response_metadata": {"next_cursor": ""},
}


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SyncRun]:
    config = AscendConfig(slack_channels=["pond"])
    monkeypatch.setenv(config.slack_bot_token_env, "fixture")
    with closing(init_db(tmp_path / "ascend.db")) as conn:
        assert advance_watermark(conn, "slack", START)
        conn.commit()
        yield SyncRun(
            conn=conn, config=config, zone=UTC, run_start=END,
            request=WindowRequest(), roster=[],
        )


def lookup_page(name: str, channel_id: str, cursor: str) -> dict:
    return {
        "ok": True, "channels": [{"name": name, "id": channel_id}],
        "response_metadata": {"next_cursor": cursor},
    }


def history_page(cursor: str, minute: int = 50) -> dict:
    message = {"ts": str(START.replace(minute=minute).timestamp()), "text": "More notes"}
    return {
        "ok": True, "messages": [message], "has_more": True,
        "response_metadata": {"next_cursor": cursor},
    }


def read(run: SyncRun, pages: list[dict]) -> tuple[dict, list[tuple[str, str | None]]]:
    replies = iter(pages)
    calls = []

    def api(token: str, method: str, params: dict | None = None, **options: int) -> dict:
        calls.append((method, (params or {}).get("cursor")))
        return next(replies)

    with patch.object(slack, "_api", api):
        result = slack_source(run, run.window("slack"))
    return result, calls


def assert_failed(run: SyncRun, result: dict) -> str:
    source(result["source"], "failed", START, END, START, False)
    assert get_watermark(run.conn, "slack") == START
    channel, = result["channels"]
    assert channel["channel"] == "pond"
    error = channel["error"]
    assert error and re.search(r"cursor|paginat", error, re.I), channel
    assert error in result["source"]["reason"]
    return error


def test_history_missing_cursor_keeps_watermark(run: SyncRun) -> None:
    page = {"ok": True, "messages": [MESSAGE], "has_more": True}
    result, calls = read(run, [POND, page])
    assert calls == [(LOOKUP, None), (HISTORY, None)]
    assert_failed(run, result)


def test_history_rejects_empty_cursor_when_more_is_promised(run: SyncRun) -> None:
    result, calls = read(run, [POND, history_page(""), LAST_PAGE])
    assert calls == [(LOOKUP, None), (HISTORY, None)]
    assert_failed(run, result)


def test_history_stops_before_following_whitespace_cursor(run: SyncRun) -> None:
    result, calls = read(run, [POND, history_page("  \t "), LAST_PAGE])
    assert calls == [(LOOKUP, None), (HISTORY, None)]
    assert_failed(run, result)


@pytest.mark.parametrize("flags", [{}, {"has_more": False}], ids=["absent", "false"])
def test_history_rejects_whitespace_cursor_without_more(run: SyncRun, flags: dict) -> None:
    page = {
        "ok": True, "messages": [MESSAGE], **flags,
        "response_metadata": {"next_cursor": "  \t "},
    }
    result, calls = read(run, [POND, page, LAST_PAGE])
    assert calls == [(LOOKUP, None), (HISTORY, None)]
    assert_failed(run, result)
    assert result["channels"][0]["message_count"] == 1


def test_history_follows_padded_cursor_until_empty_cursor(run: SyncRun) -> None:
    page = history_page(" amber ") | {"has_more": False}
    result, calls = read(run, [POND, page, LAST_PAGE])
    assert calls == [(LOOKUP, None), (HISTORY, None), (HISTORY, " amber ")]
    assert result["channels"][0]["message_count"] == 2
    source(result["source"], "complete", START, END, END, True)
    assert get_watermark(run.conn, "slack") == END


def test_history_stops_at_repeated_cursor(run: SyncRun) -> None:
    pages = [history_page("amber", 50), history_page("amber", 40)]
    result, calls = read(run, [POND, *pages, LAST_PAGE])
    assert calls == [(LOOKUP, None), (HISTORY, None), (HISTORY, "amber")]
    error = assert_failed(run, result)
    assert re.search(
        r"repeat|duplicat|seen|again|same|twice|reus|loop|cycl|progress|advanc|stall",
        error, re.I,
    ), error


def test_history_cursor_cycle_keeps_watermark(run: SyncRun) -> None:
    pages = [history_page("amber", 50), history_page("violet", 45), history_page("amber", 40)]
    result, calls = read(run, [POND, *pages, LAST_PAGE])
    assert calls == [(LOOKUP, None), (HISTORY, None), (HISTORY, "amber"), (HISTORY, "violet")]
    assert_failed(run, result)


def test_lookup_reports_whitespace_cursor_before_match(run: SyncRun) -> None:
    first = lookup_page("marsh", "C3", "  \t ")
    result, calls = read(run, [first, POND, LAST_PAGE])
    assert calls == [(LOOKUP, None)]
    assert_failed(run, result)


def test_lookup_stops_at_repeated_cursor_before_match(run: SyncRun) -> None:
    first = lookup_page("marsh", "C3", "violet")
    second = lookup_page("brook", "C1", "violet")
    result, calls = read(run, [first, second, POND, LAST_PAGE])
    assert calls == [(LOOKUP, None), (LOOKUP, "violet")]
    assert_failed(run, result)


def test_lookup_and_each_channel_history_can_reuse_a_cursor(run: SyncRun) -> None:
    run.config.slack_channels.append("brook")
    first = lookup_page("marsh", "C3", "amber")
    second = lookup_page("brook", "C1", "violet")
    result, calls = read(run, [
        first, second, POND, history_page("violet"), LAST_PAGE,
        first, second, history_page("violet"), LAST_PAGE,
    ])
    assert calls == [
        (LOOKUP, None), (LOOKUP, "amber"), (LOOKUP, "violet"),
        (HISTORY, None), (HISTORY, "violet"),
        (LOOKUP, None), (LOOKUP, "amber"),
        (HISTORY, None), (HISTORY, "violet"),
    ]
    assert [(c["channel"], c["message_count"]) for c in result["channels"]] == [
        ("pond", 2), ("brook", 2),
    ]
    source(result["source"], "complete", START, END, END, True)
    assert get_watermark(run.conn, "slack") == END
