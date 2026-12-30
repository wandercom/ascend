"""Offline contracts for channel lookup, history and activity summaries."""

import json
from datetime import UTC, datetime
from email.message import Message
from importlib import import_module
from io import BytesIO
from pkgutil import iter_modules
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from ascend import integrations


START = datetime.fromtimestamp(100, UTC)
END = datetime.fromtimestamp(200, UTC)
MATCH = {"ok": True, "channels": [{"name": "notes", "id": "C2"}]}
FIRST_PAGE = {
    "ok": True,
    "messages": [{"ts": "150", "text": "First page"}],
    "response_metadata": {"next_cursor": "older"},
}


@pytest.fixture(scope="module")
def activity():
    for info in iter_modules(integrations.__path__, integrations.__name__ + "."):
        module = import_module(info.name)
        if hasattr(module, "fetch_channel_activity"):
            return module
    pytest.fail("Missing channel activity integration")


def test_retry_after_rate_limit(activity) -> None:
    headers = Message()
    headers["Retry-After"] = "7"
    limited = HTTPError("https://example.invalid", 429, "Rate limited", headers, None)
    success = BytesIO(json.dumps(MATCH).encode())
    with (
        patch.object(activity, "urlopen", side_effect=[limited, success]),
        patch.object(activity.time, "sleep") as sleep,
    ):
        assert activity.resolve_channel_id("fixture", "notes") == "C2"
    sleep.assert_called_once_with(7)


def test_lookup_strips_hash(activity) -> None:
    with patch.object(activity, "_api", return_value=MATCH):
        assert activity.resolve_channel_id("fixture", "#notes") == "C2"


def test_lookup_follows_cursor(activity) -> None:
    first = {
        "ok": True,
        "channels": [{"name": "other", "id": "C1"}],
        "response_metadata": {"next_cursor": "more"},
    }
    with patch.object(activity, "_api", side_effect=[first, MATCH]) as api:
        assert activity.resolve_channel_id("fixture", "notes") == "C2"
    assert api.call_args.args[2]["cursor"] == "more"


@pytest.fixture
def history(activity):
    with (
        patch.object(activity, "resolve_channel_id", return_value="C2"),
        patch.object(activity, "_api") as api,
    ):
        yield api


def test_history_combines_pages(activity, history) -> None:
    history.side_effect = [FIRST_PAGE, {"ok": True, "messages": [{"ts": "120"}]}]
    result = activity.fetch_channel_activity("fixture", "notes", START, until=END)
    assert result["error"] is None
    assert result["message_count"] == 2
    assert history.call_args.args[2]["cursor"] == "older"


def test_history_reports_second_page_error(activity, history) -> None:
    history.side_effect = [FIRST_PAGE, {"ok": False, "error": "read_failed"}]
    result = activity.fetch_channel_activity("fixture", "notes", START, until=END)
    assert result["error"] == "read_failed"
    assert result["message_count"] == 1


@pytest.mark.parametrize(("stamp", "count"), [("100", 1), ("200", 0)], ids=["start", "end"])
def test_window_boundary(activity, history, stamp: str, count: int) -> None:
    history.return_value = {"ok": True, "messages": [{"ts": stamp}]}
    result = activity.fetch_channel_activity("fixture", "notes", START, until=END)
    assert result["error"] is None
    assert result["message_count"] == count
    params = history.call_args.args[2]
    assert float(params["oldest"]) == START.timestamp()
    assert float(params["latest"]) == END.timestamp()
    assert params["inclusive"] == "true"


def test_excludes_automated_activity(activity, history) -> None:
    history.return_value = {
        "ok": True,
        "messages": [
            {"subtype": "bot_message", "text": "Deadline reminder", "reply_count": 3},
            {"subtype": "channel_join"},
            {"subtype": "channel_leave"},
            {"text": "Meeting notes"},
        ],
    }
    result = activity.fetch_channel_activity("fixture", "notes", START)
    assert result["error"] is None
    assert result["message_count"] == 1
    assert result["active_threads"] == 0
    assert result["notable"] == []


def test_three_replies_make_a_thread_active(activity, history) -> None:
    history.return_value = {"ok": True, "messages": [{"reply_count": 2}, {"reply_count": 3}]}
    result = activity.fetch_channel_activity("fixture", "notes", START)
    assert result["message_count"] == 2
    assert result["active_threads"] == 1


@pytest.fixture
def ranked_texts(activity, history):
    texts = [
        "Planning deadline risk concern delayed urgent critical",
        "Planning deadline risk concern delayed urgent",
        "Planning deadline risk concern delayed",
        "Planning deadline risk concern",
        "Planning deadline risk",
        "Planning deadline",
    ]
    history.return_value = {
        "ok": True,
        "messages": [{"text": texts[i]} for i in (2, 5, 0, 3, 1, 4)],
    }
    result = activity.fetch_channel_activity("fixture", "notes", START)
    assert result["message_count"] == 6
    return [item["text"] for item in result["notable"]], texts


def test_highest_scores_first(ranked_texts) -> None:
    actual, texts = ranked_texts
    assert actual == texts[:5]


def test_default_keeps_five(ranked_texts) -> None:
    actual, _ = ranked_texts
    assert len(actual) == 5
