"""Offline checks for meeting AI failures and their audit entries."""

import json
from unittest.mock import Mock

import pytest

from ascend import summarizer
from ascend.audit import read_audit
from ascend.config import AscendConfig
from tests.test_summarizer import _client, isolated_audit as isolated_audit

TRANSCRIPT = "Review the draft"


@pytest.fixture
def denied_audit(monkeypatch: pytest.MonkeyPatch) -> Mock:
    write = Mock(side_effect=PermissionError)
    monkeypatch.setattr(summarizer, "log_operation", write)
    return write


def _failing_client() -> Mock:
    client = Mock()
    client.messages.create.side_effect = RuntimeError("Request failed")
    return client


def _operation(client: Mock, command: str) -> dict:
    client.messages.create.assert_called_once()
    entries = read_audit()
    assert len(entries) == 1
    entry = entries[0]
    assert entry["command"] == command
    assert TRANSCRIPT not in json.dumps(entry)
    return entry


def _assert_failure(client: Mock, command: str) -> None:
    entry = _operation(client, command)
    assert isinstance(entry.get("error"), str)
    assert entry["error"].strip()
    assert "result" not in entry


def test_extract_request_error_logs_failure() -> None:
    client = _failing_client()

    items = summarizer.extract_items(TRANSCRIPT, AscendConfig(), client)

    assert items == []
    _assert_failure(client, "extract_items")
    assert client.messages.create.call_args.kwargs["messages"][0]["content"] == TRANSCRIPT


def test_extract_broken_array_logs_failure() -> None:
    client = _client("broken-array")

    items = summarizer.extract_items(TRANSCRIPT, AscendConfig(), client)

    assert items == []
    _assert_failure(client, "extract_items")


def test_extract_non_list_json_logs_failure() -> None:
    client = _client("{}")

    items = summarizer.extract_items(TRANSCRIPT, AscendConfig(), client)

    assert items == []
    _assert_failure(client, "extract_items")


def test_extract_empty_array_logs_success() -> None:
    client = _client("[]")

    items = summarizer.extract_items(TRANSCRIPT, AscendConfig(), client)

    assert items == []
    entry = _operation(client, "extract_items")
    assert entry["result"] == "extracted 0 items"
    assert "error" not in entry


def test_sentiment_request_error_logs_failure() -> None:
    client = _failing_client()

    score = summarizer.analyze_sentiment(TRANSCRIPT, AscendConfig(), client)

    assert score is None
    _assert_failure(client, "analyze_sentiment")


def test_sentiment_nonnumeric_score_logs_failure() -> None:
    client = _client('{"score": "cloudy"}')

    score = summarizer.analyze_sentiment(TRANSCRIPT, AscendConfig(), client)

    assert score is None
    _assert_failure(client, "analyze_sentiment")


def test_sentiment_missing_score_logs_failure() -> None:
    client = _client("{}")

    score = summarizer.analyze_sentiment(TRANSCRIPT, AscendConfig(), client)

    assert score is None
    _assert_failure(client, "analyze_sentiment")


def test_sentiment_zero_score_logs_success() -> None:
    client = _client('{"score": 0.0}')

    score = summarizer.analyze_sentiment(TRANSCRIPT, AscendConfig(), client)

    assert score == 0.0
    entry = _operation(client, "analyze_sentiment")
    assert entry["result"] == "success"
    assert "error" not in entry


def test_prep_request_error_logs_failure() -> None:
    client = _failing_client()

    plan = summarizer.generate_prep("Olin", [], [], config=AscendConfig(), client=client)

    assert plan is None
    _assert_failure(client, "generate_prep")
    assert "Olin" in client.messages.create.call_args.kwargs["messages"][0]["content"]


def test_prep_empty_reply_logs_failure() -> None:
    client = _client("")

    plan = summarizer.generate_prep("Olin", [], [], config=AscendConfig(), client=client)

    assert plan is None
    _assert_failure(client, "generate_prep")


def test_prep_plan_logs_success() -> None:
    client = _client("Discuss the next draft.")

    plan = summarizer.generate_prep("Olin", [], [], config=AscendConfig(), client=client)

    assert plan == "Discuss the next draft."
    entry = _operation(client, "generate_prep")
    assert entry["result"] == "success"
    assert "error" not in entry


def test_summary_empty_reply_logs_failure() -> None:
    client = _client("")

    summary = summarizer.summarize_transcript(TRANSCRIPT, AscendConfig(), client)

    assert summary is None
    _assert_failure(client, "summarize_transcript")


def test_summary_request_error_logs_failure() -> None:
    client = _failing_client()

    summary = summarizer.summarize_transcript(TRANSCRIPT, AscendConfig(), client)

    assert summary is None
    _assert_failure(client, "summarize_transcript")


def test_extract_request_and_audit_write_both_fail(denied_audit: Mock) -> None:
    client = _failing_client()

    items = summarizer.extract_items(TRANSCRIPT, AscendConfig(), client)

    assert items == []
    client.messages.create.assert_called_once()
    denied_audit.assert_called_once()


def test_sentiment_request_and_audit_write_both_fail(denied_audit: Mock) -> None:
    client = _failing_client()

    score = summarizer.analyze_sentiment(TRANSCRIPT, AscendConfig(), client)

    assert score is None
    client.messages.create.assert_called_once()
    denied_audit.assert_called_once()


def test_prep_request_and_audit_write_both_fail(denied_audit: Mock) -> None:
    client = _failing_client()

    plan = summarizer.generate_prep("Olin", [], [], config=AscendConfig(), client=client)

    assert plan is None
    client.messages.create.assert_called_once()
    denied_audit.assert_called_once()


def test_summary_request_and_audit_write_both_fail(denied_audit: Mock) -> None:
    client = _failing_client()

    summary = summarizer.summarize_transcript(TRANSCRIPT, AscendConfig(), client)

    assert summary is None
    client.messages.create.assert_called_once()
    denied_audit.assert_called_once()


def test_summary_does_not_retry_denied_success_write_as_failure(denied_audit: Mock) -> None:
    client = _client("The draft needs review.")

    summarizer.summarize_transcript(TRANSCRIPT, AscendConfig(), client)

    client.messages.create.assert_called_once()
    denied_audit.assert_called_once()
